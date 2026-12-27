use std::collections::{HashMap, HashSet};
use std::fs::File;
use object::{Object, ObjectSymbol, SymbolKind, ObjectSection};
use memmap2::Mmap;
use serde::Serialize;
use rayon::prelude::*;
use pyo3::prelude::*;

fn load_and_relocate_section(
    elf_file: &object::File<'_>,
    section_name: &str,
) -> Vec<u8> {
    let section = match elf_file.section_by_name(section_name) {
        Some(s) => s,
        None => return Vec::new(),
    };
    
    let mut data = section.data().unwrap_or(&[]).to_vec();
    
    for (offset, reloc) in section.relocations() {
        let symbol_value = match reloc.target() {
            object::RelocationTarget::Symbol(idx) => {
                if let Ok(sym) = elf_file.symbol_by_index(idx) {
                    sym.address()
                } else {
                    0
                }
            }
            object::RelocationTarget::Section(idx) => {
                if let Ok(sec) = elf_file.section_by_index(idx) {
                    sec.address()
                } else {
                    0
                }
            }
            _ => 0,
        };
        
        let size = (reloc.size() / 8) as usize; // in bytes
        let offset = offset as usize;
        // checked_add: a malformed r_offset near usize::MAX must be skipped,
        // not wrap past the bounds check and panic on the slice (a Rust panic
        // crosses the FFI boundary as PanicException, which the Python-side
        // `except Exception` fallback would NOT catch).
        let end = match offset.checked_add(size) {
            Some(e) => e,
            None => continue,
        };
        if (size != 4 && size != 8) || end > data.len() {
            continue;
        }
        let is_little_endian = elf_file.is_little_endian();

        // ELF REL relocations (used by ARM, among others) store the addend
        // *in place* in the section bytes; object's reloc.addend() is 0 for
        // them. Overwriting with `symbol_value + 0` zeroes every DWARF
        // string/type offset in an ET_REL object (KI-01). Read the existing
        // bytes as the addend instead; RELA keeps its explicit addend.
        let addend: i64 = if reloc.has_implicit_addend() {
            if size == 4 {
                let raw = data[offset..offset + 4].try_into().map(|b| {
                    if is_little_endian { u32::from_le_bytes(b) } else { u32::from_be_bytes(b) }
                }).unwrap_or(0);
                raw as i32 as i64 // sign-extend, as a linker would
            } else {
                data[offset..offset + 8].try_into().map(|b| {
                    if is_little_endian { u64::from_le_bytes(b) } else { u64::from_be_bytes(b) }
                }).unwrap_or(0) as i64
            }
        } else {
            reloc.addend()
        };

        let mut value = symbol_value.wrapping_add(addend as u64);
        // PC-relative: value = S + A - P, where P is the place being
        // relocated (section address is 0 in an ET_REL object, so P is just
        // the offset). Note: object 0.32 maps e.g. i386 R_386_PC32 and
        // x86-64 R_X86_64_PC32 to Relative, but NOT ARM's R_ARM_REL32 —
        // that arrives as RelocationKind::Elf(3) with size 0 and is skipped
        // by the size guard above (DWARF offset relocations are absolute,
        // so this does not affect the KI-01 fix).
        if matches!(reloc.kind(), object::RelocationKind::Relative) {
            value = value.wrapping_sub(section.address().wrapping_add(offset as u64));
        }

        if size == 4 {
            let bytes = if is_little_endian {
                (value as u32).to_le_bytes()
            } else {
                (value as u32).to_be_bytes()
            };
            data[offset..offset + 4].copy_from_slice(&bytes);
        } else {
            let bytes = if is_little_endian {
                value.to_le_bytes()
            } else {
                value.to_be_bytes()
            };
            data[offset..offset + 8].copy_from_slice(&bytes);
        }
    }

    data
}

type Reader<'a> = gimli::EndianSlice<'a, gimli::RunTimeEndian>;

/// The name in `symbols` (start, size, name; sorted by start) covering `offset`:
/// the last one starting at or before it (zero-size symbols cover to the next).
fn symbol_covering(symbols: &[(u64, u64, String)], offset: u64) -> Option<&str> {
    let i = symbols.partition_point(|(a, _, _)| *a <= offset);
    if i == 0 {
        return None;
    }
    let (start, size, name) = &symbols[i - 1];
    if *size > 0 && offset >= start + size {
        return None;
    }
    Some(name)
}

/// Where in its target section a section-relative relocation points. PC-relative
/// addends depend on the instruction's encoding, and an in-place addend is only
/// readable as a plain word, so those stay unknown rather than name a neighbour.
fn section_target_offset(
    code: &[u8],
    offset: u64,
    reloc: &object::Relocation,
    is_little_endian: bool,
) -> Option<u64> {
    if matches!(reloc.kind(), object::RelocationKind::Relative) {
        return None;
    }
    let addend = if reloc.has_implicit_addend() {
        if reloc.size() != 32 {
            return None;
        }
        let at = offset as usize;
        let raw: [u8; 4] = code.get(at..at + 4)?.try_into().ok()?;
        let word = if is_little_endian { u32::from_le_bytes(raw) } else { u32::from_be_bytes(raw) };
        word as i32 as i64
    } else {
        reloc.addend()
    };
    u64::try_from(addend).ok()
}

/// V850 family machine numbers: V800 (Renesas CC-RH), V850, and the pre-ABI
/// number old Cygnus/GHS tools wrote. All are RH850-compatible encodings.
const V850_MACHINES: [u16; 3] = [36, 87, 0x9080];

fn elf_machine(bytes: &[u8]) -> u16 {
    match bytes.get(18..20) {
        Some(b) if bytes.get(5) == Some(&2) => u16::from_be_bytes([b[0], b[1]]),
        Some(b) => u16::from_le_bytes([b[0], b[1]]),
        None => 0,
    }
}

/// Whether a section holds instructions. By its flags, not its name: compilers
/// put code in sections the project names (`#pragma ghs section text=".os_code"`,
/// AUTOSAR MemMap), and only looking at `.text*` lost all of their calls.
fn is_code_section(section: &object::Section<'_, '_>) -> bool {
    const SHF_EXECINSTR: u64 = 0x4;
    if section.kind() == object::SectionKind::Text {
        return true;
    }
    if let object::SectionFlags::Elf { sh_flags } = section.flags() {
        if sh_flags & SHF_EXECINSTR != 0 {
            return true;
        }
    }
    let name = section.name().unwrap_or("");
    name == ".text" || name.starts_with(".text.")
}

/// Length in bytes of the V850E/RH850 instruction whose first two halfwords are
/// `a` and `b`.
fn v850_length(a: u16, b: u16) -> usize {
    let opcode = (a >> 5) & 0x3f;
    let reg2 = a >> 11;
    match opcode {
        0x17 if reg2 == 0 => 6,                  // jarl/jr disp32
        0x00..=0x2f => 2,
        0x31 if reg2 == 0 => 6,                  // mov imm32
        0x37 if reg2 == 0 && b & 1 == 0 => 6,    // jmp disp32[reg1]
        0x3c | 0x3d if reg2 == 0 && b & 1 == 1 => match b & 0x1f {
            0x01 | 0x03 => 4,                    // prepare
            0x0b | 0x13 => 6,                    // prepare, imm16
            0x1b => 8,                           // prepare, imm32
            _ => 6,                              // ld/st disp23
        },
        _ => 4,
    }
}

/// The displacement of a direct call or jump: `jarl`/`jr`, disp22 or disp32.
fn v850_branch(a: u16, b: u16, c: u16) -> Option<i64> {
    if a & 0x07c0 == 0x0780 && b & 1 == 0 {
        let raw = ((a as u32 & 0x3f) << 16) | b as u32;
        return Some((((raw << 10) as i32) >> 10) as i64);
    }
    if a & 0xffe0 == 0x02e0 && b & 1 == 0 {
        return Some(((c as u32) << 16 | b as u32) as i32 as i64);
    }
    None
}

/// `switch reg1`: a table of halfwords follows, offsets in halfwords from its start.
fn v850_is_switch(a: u16) -> bool {
    a & 0xffe0 == 0x0040 && a & 0x1f != 0
}

/// Whether a function whose address is in register `reg` at `at` is called before
/// the function making the reference ends at `end`: compilers reach far functions
/// that way. Follows copies of the address, and stops where the register is
/// loaded with something else or a call may change it. All offsets in the section.
fn v850_register_called(half: &dyn Fn(usize) -> u16, at: usize, end: usize, reg: u16) -> bool {
    let mut live: u32 = 1 << reg;
    let holds = |live: u32, r: u16| r != 0 && live & (1 << r) != 0;
    // A call may change r1, r6 to r19 and lp.
    const CALLER_SAVED: u32 = 1 << 1 | 0x000f_ffc0 | 1 << 31;
    let mut to_return = false;                       // in EIPC or FEPC, as startup code does
    let mut at = at;
    for _ in 0..2000 {
        if at + 2 > end || (live == 0 && !to_return) {
            return false;
        }
        let (a, b) = (half(at), half(at + 2));
        let (opcode, reg1, reg2) = ((a >> 5) & 0x3f, a & 0x1f, a >> 11);
        let length = v850_length(a, b);
        at += length;
        // jmp [reg1]
        if a & 0xffe0 == 0x0060 {
            return holds(live, reg1);
        }
        match opcode {
            // jarl [reg1], reg3
            0x3f if reg2 == 0x18 && b & 0x07ff == 0x0160 => {
                if holds(live, reg1) {
                    return true;
                }
                live &= !CALLER_SAVED;
            }
            // dispose, which can end in a jump
            0x32 | 0x33 if reg2 == 0 => if b & 0x1f != 0 {
                return holds(live, b & 0x1f);
            },
            0x3f if b == 0x0148 || b == 0x014a => return to_return,       // eiret, feret
            0x3f if b == 0x0020 => {                                      // ldsr reg, EIPC/FEPC
                if (reg2 == 0 || reg2 == 2) && holds(live, reg1) {
                    to_return = true;
                }
            }
            // jr leaves; jarl calls. disp22 and disp32
            0x3c | 0x3d if b & 1 == 0 => {
                if reg2 == 0 {
                    return false;
                }
                live &= !CALLER_SAVED;
            }
            0x17 if reg2 == 0 => {
                if reg1 == 0 {
                    return false;
                }
                live &= !CALLER_SAVED;
            }
            // mov reg1, reg2 and movea imm, reg1, reg2: a copy, or a second half
            0x00 if reg2 != 0 => if holds(live, reg1) { live |= 1 << reg2 } else { live &= !(1 << reg2) },
            0x31 if reg2 != 0 => if holds(live, reg1) { live |= 1 << reg2 } else { live &= !(1 << reg2) },
            0x31 => live &= !(1 << reg1),                                 // mov imm32
            0x04..=0x07 if reg2 == 0 => live &= !(1 << reg1),             // zxb, sxb, zxh, sxh
            // Leaving the straight line: br disp9 and disp17, jmp disp32[reg], switch.
            0x2c..=0x2f if a & 0xf == 5 => return false,
            0x3f if reg2 == 0 && b & 1 == 1 && a & 0xf == 5 => return false,
            0x37 if reg2 == 0 && b & 1 == 0 => return false,
            0x02 if reg2 == 0 && reg1 != 0 => return false,
            // ld disp23: the register is in the second halfword; ld.dw fills two.
            0x3c | 0x3d if reg2 == 0 && matches!(b & 0xf, 0x5 | 0x7 | 0x9) => {
                live &= !(1 << (b >> 11));
                if opcode == 0x3d && b & 0xf == 0x9 {
                    live &= !(1 << (b >> 11 | 1));
                }
            }
            // Compares, stores, bit operations and branches write no register.
            0x0b | 0x0f | 0x13 | 0x1c..=0x1f | 0x24..=0x27 | 0x2c..=0x2f | 0x3a | 0x3b | 0x3e => {}
            0x28..=0x2b if a & 1 == 1 => {}                               // sst.w
            0x3f if b & 1 == 1 => live &= !(1 << reg2),                   // ld.hu
            0x3f => live &= !(1 << reg2 | 1 << (b >> 11)),
            _ => live &= !(1 << reg2),
        }
    }
    false
}

/// Whether the relocation at `offset` belongs to an instruction that calls or
/// jumps, or loads an address that is then called. Anything else only takes the
/// function's address, such as registering a callback, and is no call. `end`: of
/// the function.
fn v850_calls(half: &dyn Fn(usize) -> u16, offset: usize, end: usize) -> bool {
    let (a, b) = (half(offset), half(offset + 2));
    if (a & 0x07c0 == 0x0780 && b & 1 == 0)          // jarl/jr disp22
        || (a & 0xffe0 == 0x07e0 && b & 1 == 1)      // bcond disp17
        || a & 0x0780 == 0x0580                      // bcond disp9
        || a & 0xffe0 == 0x02e0 {                    // jarl/jr disp32, named at its start
        return true;
    }
    if offset < 2 {
        return false;
    }
    let before = half(offset - 2);
    if before & 0xffe0 == 0x02e0 || before == 0x06e0 {
        return true;                                 // jarl/jr disp32, jmp disp32[r0]
    }
    // mov imm32 / movea / movhi into a register that is called further on.
    let (opcode, reg2) = ((before >> 5) & 0x3f, before >> 11);
    let reg = match (opcode, reg2) {
        (0x31, 0) => before & 0x1f,
        (0x31, _) | (0x32, 1..) => reg2,
        _ => return false,
    };
    v850_register_called(half, offset - 2 + v850_length(before, a), end, reg)
}

/// The same question for the other processors, by the kind of relocation: the ones
/// in call and jump instructions. For a processor that isn't listed, everything
/// that isn't a plain address.
fn relocation_calls(machine: u16, kind: object::RelocationKind, before: Option<u8>) -> bool {
    use object::RelocationKind::*;
    match (machine, kind) {
        (_, Absolute) => false,
        (_, PltRelative) => true,
        (40, Elf(t)) => matches!(t, 1 | 10 | 27..=30 | 51 | 102 | 103),   // ARM
        (44, Elf(t)) => matches!(t, 3 | 4),                              // TriCore 24REL, 24ABS
        (183, Elf(t)) => matches!(t, 279 | 280 | 282 | 283),             // AArch64
        (20, Elf(t)) => matches!(t, 2 | 7..=13 | 18 | 216..=218),        // PowerPC, VLE
        (243, Elf(t)) => matches!(t, 16..=19 | 44 | 45),                 // RISC-V
        (3 | 62, Relative) => matches!(before, Some(0xe8 | 0xe9)),       // x86 call, jmp
        (40 | 44 | 183 | 20 | 243 | 3 | 62, _) => false,
        _ => true,
    }
}

/// References by the function that makes them: (name, section, start) -> targets.
/// Two `static` functions may share a name, so the name alone isn't enough.
type References = HashMap<(String, usize, u64), HashSet<String>>;

/// The pairs that hold for every function of a name. Where two functions share
/// one, `a.c: process -> A_Out` and `b.c: process -> B_Out` would otherwise
/// become a way from A's callers to B_Out that doesn't exist.
fn certain_pairs(found: &References, instances: &HashMap<String, usize>) -> Vec<CallEdge> {
    let mut by_name: HashMap<&str, HashMap<&str, usize>> = HashMap::new();
    for ((name, _, _), targets) in found {
        let counts = by_name.entry(name).or_default();
        for target in targets {
            *counts.entry(target).or_insert(0) += 1;
        }
    }
    let mut out: Vec<CallEdge> = by_name.iter().flat_map(|(name, counts)| {
        let all = instances.get(*name).copied().unwrap_or(1);
        counts.iter().filter(move |(_, n)| **n >= all).map(|(target, _)| CallEdge {
            from: name.to_string(), to: target.to_string() })
    }).collect();
    out.sort(); // deterministic JSON output
    out
}

#[derive(Serialize, Default)]
struct CodeSection {
    name: String,
    size: u64,
    functions: usize,
    relocations: usize,
}

/// What the call extraction saw, so an import that finds no links can say why.
#[derive(Serialize, Default)]
struct ReferenceInfo {
    machine: u16,
    relocatable: bool,
    code_sections: Vec<CodeSection>,
    /// References named by a relocation, and calls read from the instructions.
    from_relocations: usize,
    from_instructions: usize,
    /// Relocations outside any known function, and ones without a usable target.
    outside_functions: usize,
    unresolved_targets: usize,
    /// Names several functions of this file share.
    ambiguous: Vec<String>,
    /// Weak functions of this file: another file's can take their place.
    weak: Vec<String>,
}

/// Compiler-verified references of an object file or image.
///
/// Every relocation in a code section is a reference from the function whose
/// [address, address+size) range covers the relocation offset to the named
/// target symbol. A defined data symbol is a data reference (a literal-pool load
/// of a global); so is a section-relative target inside one, which is how a
/// `static` variable is usually addressed. A section-relative target that is
/// exactly a function's start means that function (a `static` one). A function or
/// an undefined symbol is a call only when the instruction calls it (`v850_calls`,
/// `relocation_calls`). Otherwise its address is taken, and it's listed with the
/// data references: a callback that is registered isn't called there. A read
/// can't be told from a write.
///
/// A call inside one section needs no relocation: the assembler fills it in. For
/// the V850 family (RH850) those are read from the instructions, in objects and
/// in linked images alike. Only a branch to exactly a function's start counts.
fn extract_references(
    elf_file: &object::File<'_>,
    machine: u16,
) -> (Vec<CallEdge>, Vec<CallEdge>, ReferenceInfo) {
    use object::RelocationTarget;

    let v850 = V850_MACHINES.contains(&machine);
    let relocatable = elf_file.kind() == object::ObjectKind::Relocatable;
    let mut info = ReferenceInfo { machine, relocatable, ..Default::default() };

    // A Thumb function's symbol has bit 0 set, which isn't part of its address.
    let code_mask: u64 = if elf_file.architecture() == object::Architecture::Arm { !1 } else { !0 };

    let code_sections: HashSet<object::SectionIndex> = elf_file.sections()
        .filter(is_code_section).map(|s| s.index()).collect();

    // Function and data ranges per section, sorted by start.
    let mut functions: HashMap<object::SectionIndex, Vec<(u64, u64, String)>> = HashMap::new();
    let mut variables: HashMap<object::SectionIndex, Vec<(u64, u64, String)>> = HashMap::new();
    let mut labels: HashMap<object::SectionIndex, Vec<(u64, u64, String)>> = HashMap::new();
    for sym in elf_file.symbols() {
        let idx = match sym.section() {
            object::SymbolSection::Section(idx) => idx,
            _ => continue,
        };
        let (ranges, mask) = match sym.kind() {
            SymbolKind::Text => (&mut functions, code_mask),
            SymbolKind::Data => (&mut variables, !0),
            // Assembly routines often have no type: a global label in code.
            SymbolKind::Unknown | SymbolKind::Label
                if sym.is_global() && code_sections.contains(&idx) => (&mut labels, code_mask),
            _ => continue,
        };
        if let Ok(name) = sym.name() {
            if !name.is_empty() {
                ranges.entry(idx).or_default().push(
                    (sym.address() & mask, sym.size(), name.to_string()));
            }
        }
    }
    for v in functions.values_mut().chain(variables.values_mut()) {
        v.sort_by(|a, b| a.0.cmp(&b.0));
    }
    // A label inside a sized function is a place in it, not another routine.
    for (idx, found) in labels {
        let known = functions.entry(idx).or_default();
        let new: Vec<_> = found.into_iter()
            .filter(|(at, _, _)| !known.iter().any(
                |(start, size, _)| at == start || (at > start && at < &(start + size))))
            .collect();
        known.extend(new);
        known.sort_by(|a, b| a.0.cmp(&b.0));
    }

    for v in functions.values_mut() {
        v.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.2.cmp(&b.2)));
        v.dedup();
    }

    let is_little_endian = elf_file.is_little_endian();
    let mut edges: References = HashMap::new();
    let mut data_refs: References = HashMap::new();

    // How many functions have a name. An alias is another name, not another function.
    let mut instances: HashMap<String, usize> = HashMap::new();
    for (_, _, name) in functions.values().flatten() {
        *instances.entry(name.clone()).or_insert(0) += 1;
    }

    // Functions by address. In an image, addresses are absolute and calls cross
    // sections. Sections can share addresses (overlays, a RAM area per core).
    let mut starts: HashMap<u64, Vec<(object::SectionIndex, &str)>> = HashMap::new();
    if v850 {
        for section in elf_file.sections() {
            for (at, _, name) in functions.get(&section.index()).into_iter().flatten() {
                starts.entry(*at).or_default().push((section.index(), name));
            }
        }
    }
    let functions_at = |address: u64, from: object::SectionIndex| -> Vec<&str> {
        let found = match starts.get(&address) {
            Some(f) => f,
            None => return Vec::new(),
        };
        let own: Vec<&str> = found.iter().filter(|(s, _)| *s == from).map(|(_, n)| *n).collect();
        if !own.is_empty() || relocatable {
            return own;
        }
        if found.iter().any(|(s, _)| *s != found[0].0) {
            return Vec::new();                       // no way to tell which one is there
        }
        found.iter().map(|(_, n)| *n).collect()
    };

    for section in elf_file.sections() {
        if !code_sections.contains(&section.index()) {
            continue;
        }
        let none = Vec::new();
        let funcs = functions.get(&section.index()).unwrap_or(&none);
        let code = section.data().unwrap_or(&[]);
        let half = |at: usize| -> u16 {
            match code.get(at..at + 2) {
                Some(b) if is_little_endian => u16::from_le_bytes([b[0], b[1]]),
                Some(b) => u16::from_be_bytes([b[0], b[1]]),
                None => 0,
            }
        };
        // The functions covering an offset: more than one when they are aliases.
        let covering = |offset: u64| -> Vec<(String, usize, u64)> {
            let i = funcs.partition_point(|(a, _, _)| *a <= offset);
            let start = match i.checked_sub(1) {
                Some(last) => funcs[last].0,
                None => return Vec::new(),
            };
            funcs[..i].iter().rev().take_while(|f| f.0 == start)
                .filter(|(at, size, _)| *size == 0 || offset < at + size)
                .map(|(at, _, name)| (name.clone(), section.index().0, *at)).collect()
        };
        let base = section.address();
        // Constants between routines: a routine without a size ends there, too.
        let constants: Vec<u64> = variables.get(&section.index()).into_iter().flatten()
            .map(|v| v.0).collect();
        let end_of = |start: u64, size: u64| -> u64 {
            let section_end = base + code.len() as u64;
            if size > 0 {
                return (start + size).min(section_end);
            }
            funcs[funcs.partition_point(|f| f.0 <= start)..].iter().map(|f| f.0).take(1)
                .chain(constants.iter().copied().filter(|a| *a > start))
                .min().unwrap_or(section_end).min(section_end)
        };
        let mut relocated: HashSet<u64> = HashSet::new();
        let mut count = 0;
        for (offset, reloc) in section.relocations() {
            count += 1;
            // A linked image can keep its relocations. Its instructions are final,
            // so on V850 they say more.
            if v850 && !relocatable {
                continue;
            }
            relocated.insert(offset);
            let target = match reloc.target() {
                RelocationTarget::Symbol(idx) => match elf_file.symbol_by_index(idx) {
                    Ok(s) => s,
                    Err(_) => { info.unresolved_targets += 1; continue }
                },
                _ => { info.unresolved_targets += 1; continue }
            };
            let callers = covering(offset);
            if callers.is_empty() {
                info.outside_functions += 1;
                continue;
            }
            let is_call = if v850 {
                let start = callers[0].2;
                let first = funcs.partition_point(|f| f.0 < start);
                let size = funcs[first..].iter().take_while(|f| f.0 == start)
                    .map(|f| f.1).max().unwrap_or(0);
                v850_calls(&half, offset as usize, end_of(start, size) as usize)
            } else {
                let place = offset.wrapping_sub(if relocatable { 0 } else { base }) as usize;
                let before = place.checked_sub(1).and_then(|at| code.get(at)).copied();
                relocation_calls(machine, reloc.kind(), before)
            };
            let mut names: Vec<String> = Vec::new();
            let mut is_data = false;
            if target.kind() == SymbolKind::Section {
                let idx = target.section_index();
                let at = section_target_offset(code, offset, &reloc, is_little_endian)
                    // V850 PC-relative addends are the plain distance into the section.
                    .or_else(|| if v850 && !reloc.has_implicit_addend() {
                        u64::try_from(reloc.addend()).ok()
                    } else {
                        None
                    });
                let variable = idx.and_then(|idx| variables.get(&idx)).zip(at)
                    .and_then(|(symbols, at)| symbol_covering(symbols, at));
                if let Some(name) = variable {
                    names.push(name.to_string());
                    is_data = true;
                } else if let Some((symbols, at)) = idx.and_then(|idx| functions.get(&idx)).zip(at) {
                    names.extend(symbols.iter().filter(|(start, _, _)| *start == at & code_mask)
                        .map(|(_, _, name)| name.clone()));
                }
            } else if let Ok(n) = target.name() {
                if !n.is_empty() {
                    names.push(n.to_string());
                    is_data = target.kind() == SymbolKind::Data;
                }
            }
            if names.is_empty() {
                info.unresolved_targets += 1;
                continue;
            }
            info.from_relocations += 1;
            let found = if is_data || !is_call { &mut data_refs } else { &mut edges };
            for caller in callers {
                found.entry(caller).or_default().extend(names.iter().cloned());
            }
        }
        info.code_sections.push(CodeSection {
            name: section.name().unwrap_or("").to_string(),
            size: section.size(), functions: funcs.len(), relocations: count,
        });

        if !v850 {
            continue;
        }
        for (start, size, caller) in funcs {
            let end = end_of(*start, *size);
            let mut at = *start;
            let mut upper: [Option<u32>; 32] = [None; 32];   // registers movhi has loaded
            let mut most: Option<(u64, u64)> = None;         // (place, limit) of a cmp imm5
            while at >= base && at + 2 <= end {
                let i = (at - base) as usize;
                let (a, b, c) = (half(i), half(i + 2), half(i + 4));
                let (opcode, reg1, reg2) = ((a >> 5) & 0x3f, a & 0x1f, a >> 11);
                if v850_is_switch(a) {
                    // Its table ends where the first of its cases begins, or after as
                    // many entries as the check just before it lets through.
                    let table = at + 2;
                    let mut stop = match most {
                        Some((place, limit)) if at - place <= 12 => end.min(table + 2 * (limit + 1)),
                        _ => end,
                    };
                    let mut entry = table;
                    while entry + 2 <= stop {
                        let to = half((entry - base) as usize) as i16 as i64;
                        let case = table as i64 + 2 * to;
                        if case < *start as i64 || case >= end as i64 {
                            stop = entry;                    // not in this function: no entry
                            break;
                        }
                        if to > 0 {
                            stop = stop.min(case as u64);
                        }
                        entry += 2;
                    }
                    at = stop.max(table);
                    continue;
                }
                if opcode == 0x13 && reg1 < 16 {
                    most = Some((at, reg1 as u64));
                }
                let length = v850_length(a, b) as u64;
                if at + length <= end && !(0..length).any(|k| relocated.contains(&(at + k))) {
                    // An address in a register, when it's called from there.
                    let far = |value: u32, reg: u16| -> Option<u64> {
                        let to = value as u64;
                        (starts.contains_key(&to) && v850_register_called(
                            &half, i + length as usize, (end - base) as usize, reg)).then_some(to)
                    };
                    let word = (c as u32) << 16 | b as u32;
                    let loaded = match (opcode, reg2) {
                        _ if relocatable => None,            // addresses aren't known yet
                        (0x31, 0) => far(word, reg1),
                        (0x31, _) => upper[reg1 as usize].and_then(
                            |hi| far(hi.wrapping_add(b as i16 as i32 as u32), reg2)),
                        _ if a == 0x06e0 && b & 1 == 0 => Some(word as u64),   // jmp disp32[r0]
                        _ => None,
                    };
                    if opcode == 0x32 && reg2 != 0 {
                        upper[reg2 as usize] = (reg1 == 0).then_some((b as u32) << 16);
                    } else if opcode == 0x31 {
                        upper[if reg2 == 0 { reg1 } else { reg2 } as usize] = None;
                    }
                    if let Some(target) = v850_branch(a, b, c)
                        .map(|distance| at.wrapping_add(distance as u64) & 0xffff_ffff).or(loaded) {
                        if target != *start {
                            let callees = functions_at(target, section.index());
                            if !callees.is_empty() {
                                info.from_instructions += 1;
                                edges.entry((caller.clone(), section.index().0, *start))
                                    .or_default().extend(callees.iter().map(|c| c.to_string()));
                            }
                        }
                    }
                }
                at += length;
            }
        }
    }

    // One global function and a static one of the same name are two as well.
    info.ambiguous = instances.iter().filter(|(_, n)| **n > 1).map(|(k, _)| k.clone()).collect();
    info.ambiguous.sort();
    info.weak = elf_file.symbols().filter(|s| s.is_weak() && s.kind() == SymbolKind::Text)
        .filter_map(|s| s.name().ok().map(str::to_string)).collect();
    (certain_pairs(&edges, &instances), certain_pairs(&data_refs, &instances), info)
}

#[derive(Serialize)]
struct Symbol {
    name: String,
    address: u64,
    size: u64,
    symbol_type: String,
    binding: String,
    section: String,
}

#[derive(Serialize, Clone)]
struct Function {
    name: String,
    address: u64,
    size: u64,
    parameters: Vec<HashMap<String, String>>,
    return_type: String,
}

#[derive(Serialize, Clone)]
struct Field {
    name: String,
    #[serde(rename = "type")]
    field_type: String,
}

#[derive(Serialize, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
struct CallEdge {
    from: String,
    to: String,
}

#[derive(Serialize, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
struct InlinedCall {
    /// The function whose body was inlined (the callee).
    name: String,
    /// The subprogram it was inlined into (the caller).
    caller: String,
}

struct TypeInfo {
    tag: gimli::DwTag,
    name: String,
    type_offset: Option<usize>, // absolute offset in .debug_info
}

struct Typedef {
    name: String,
    type_offset: Option<usize>,
}

struct CUResult {
    func_params: HashMap<String, Vec<HashMap<String, String>>>,
    structures: HashMap<String, Vec<Field>>,
    struct_by_offset: HashMap<usize, Vec<Field>>,
    global_vars: HashMap<String, String>,
    typedefs: Vec<Typedef>,
    inlined: HashSet<InlinedCall>,
}



fn get_die_name(
    dwarf: &gimli::Dwarf<Reader<'_>>,
    unit: &gimli::Unit<Reader<'_>>,
    entry: &gimli::DebuggingInformationEntry<Reader<'_>>
) -> Option<String> {
    if let Some(attr) = entry.attr_value(gimli::DW_AT_name).unwrap_or(None) {
        if let Some(s) = dwarf.attr_string(unit, attr).ok() {
            return Some(s.to_string_lossy().into_owned());
        }
    }
    None
}

fn get_absolute_type_offset(
    unit: &gimli::Unit<Reader<'_>>,
    entry: &gimli::DebuggingInformationEntry<Reader<'_>>
) -> Option<usize> {
    if let Some(attr_val) = entry.attr_value(gimli::DW_AT_type).unwrap_or(None) {
        match attr_val {
            gimli::AttributeValue::UnitRef(offset) => {
                return Some(offset.to_debug_info_offset(&unit.header).unwrap().0);
            }
            gimli::AttributeValue::DebugInfoRef(offset) => {
                return Some(offset.0);
            }
            _ => {}
        }
    }
    None
}

fn get_abstract_origin_offset(
    unit: &gimli::Unit<Reader<'_>>,
    entry: &gimli::DebuggingInformationEntry<Reader<'_>>
) -> Option<usize> {
    if let Some(attr_val) = entry.attr_value(gimli::DW_AT_abstract_origin).unwrap_or(None) {
        match attr_val {
            gimli::AttributeValue::UnitRef(offset) => {
                return offset.to_debug_info_offset(&unit.header).map(|o| o.0);
            }
            gimli::AttributeValue::DebugInfoRef(offset) => {
                return Some(offset.0);
            }
            _ => {}
        }
    }
    None
}

fn resolve_type_name(offset: usize, type_map: &HashMap<usize, TypeInfo>) -> String {
    let mut seen = HashSet::new();
    resolve_type_name_recursive(offset, type_map, &mut seen)
}

fn resolve_type_name_recursive(
    offset: usize,
    type_map: &HashMap<usize, TypeInfo>,
    seen: &mut HashSet<usize>
) -> String {
    if seen.contains(&offset) {
        return "loop".to_string();
    }
    seen.insert(offset);

    let info = match type_map.get(&offset) {
        Some(i) => i,
        None => return "unknown".to_string(),
    };

    let result = match info.tag {
        gimli::DW_TAG_base_type => {
            if info.name.is_empty() {
                "void".to_string()
            } else {
                info.name.clone()
            }
        }
        gimli::DW_TAG_typedef => info.name.clone(),
        gimli::DW_TAG_structure_type => {
            if info.name.is_empty() {
                "struct <anon>".to_string()
            } else {
                format!("struct {}", info.name)
            }
        }
        gimli::DW_TAG_class_type => {
            if info.name.is_empty() {
                "class <anon>".to_string()
            } else {
                info.name.clone()
            }
        }
        gimli::DW_TAG_union_type => {
            if info.name.is_empty() {
                "union <anon>".to_string()
            } else {
                format!("union {}", info.name)
            }
        }
        gimli::DW_TAG_pointer_type => {
            if let Some(type_offset) = info.type_offset {
                format!("{}*", resolve_type_name_recursive(type_offset, type_map, seen))
            } else {
                "void*".to_string()
            }
        }
        gimli::DW_TAG_const_type => {
            if let Some(type_offset) = info.type_offset {
                format!("const {}", resolve_type_name_recursive(type_offset, type_map, seen))
            } else {
                "const void".to_string()
            }
        }
        gimli::DW_TAG_volatile_type => {
            if let Some(type_offset) = info.type_offset {
                format!("volatile {}", resolve_type_name_recursive(type_offset, type_map, seen))
            } else {
                "volatile void".to_string()
            }
        }
        gimli::DW_TAG_array_type => {
            if let Some(type_offset) = info.type_offset {
                format!("{}[]", resolve_type_name_recursive(type_offset, type_map, seen))
            } else {
                "array".to_string()
            }
        }
        _ => {
            if !info.name.is_empty() {
                info.name.clone()
            } else {
                "unknown".to_string()
            }
        }
    };

    seen.remove(&offset);
    result
}

#[pyfunction]
fn compute_md5(py: Python<'_>, elf_path: &str) -> PyResult<String> {
    // Release the GIL while hashing so the caller's other Python threads
    // (e.g. the Qt event loop) keep running during large-file I/O.
    py.allow_threads(|| {
        let file = File::open(elf_path)
            .map_err(|e| pyo3::exceptions::PyFileNotFoundError::new_err(format!("Failed to open ELF file: {}", e)))?;
        let mmap = unsafe { Mmap::map(&file) }
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("Failed to memory map ELF file: {}", e)))?;
        let digest = md5::compute(&mmap);
        Ok(format!("{:x}", digest))
    })
}

#[pyfunction]
fn parse_elf(py: Python<'_>, elf_path: &str) -> PyResult<String> {
    // Release the GIL for the whole parse: no Python objects are touched
    // until the JSON string result crosses back over the boundary.
    py.allow_threads(|| parse_elf_impl(elf_path))
}

fn parse_elf_impl(elf_path: &str) -> PyResult<String> {
    let file = File::open(elf_path)
        .map_err(|e| pyo3::exceptions::PyFileNotFoundError::new_err(format!("Failed to open ELF file: {}", e)))?;
    let mmap = unsafe { Mmap::map(&file) }
        .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("Failed to memory map ELF file: {}", e)))?;

    // LTO objects are compiler IR, not machine code — refuse with a clear
    // reason instead of importing nonsense (or a confusing parse error).
    if mmap.len() >= 4 && &mmap[0..4] == b"BC\xC0\xDE" {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "LTO object: this file is LLVM bitcode (compiler intermediate), not \
             machine code. Rebuild without -flto to import it."));
    }
    let elf_file = object::File::parse(&*mmap)
        .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("Failed to parse ELF headers: {}", e)))?;
    for section in elf_file.sections() {
        if section.name().unwrap_or("").starts_with(".gnu.lto_") {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "LTO object: this file carries GCC .gnu.lto_* sections (compiler \
                 intermediate), not usable machine code. Rebuild without -flto to \
                 import it."));
        }
    }

    // Compute hexadecimal MD5 hash of the memory-mapped file natively in Rust
    let digest = md5::compute(&mmap);
    let elf_hash = format!("{:x}", digest);

    // Compiler-verified references, from relocations and RH850 instructions.
    let (call_edges, data_refs, reference_info) =
        extract_references(&elf_file, elf_machine(&mmap));

    // 1. Extract symbols
    let mut symbols = Vec::new();
    let mut functions = Vec::new();

    for symbol in elf_file.symbols() {
        let name = match symbol.name() {
            Ok(n) => {
                if n.is_empty() { continue; }
                n.to_string()
            }
            Err(_) => continue,
        };

        let sym_type = match symbol.kind() {
            SymbolKind::Text => "STT_FUNC",
            SymbolKind::Data => "OBJECT",
            SymbolKind::Section => "SECTION",
            SymbolKind::File => "FILE",
            SymbolKind::Label => "NOTYPE",
            _ => "UNKNOWN",
        };

        let binding = if symbol.is_weak() {
            "STB_WEAK"
        } else if symbol.is_global() {
            "STB_GLOBAL"
        } else {
            "STB_LOCAL"
        };

        let section = match symbol.section() {
            object::SymbolSection::Undefined => "UNDEF".to_string(),
            object::SymbolSection::Absolute => "ABS".to_string(),
            object::SymbolSection::Common => "COMMON".to_string(),
            object::SymbolSection::Section(idx) => {
                elf_file.section_by_index(idx)
                    .map(|s| s.name().unwrap_or("UNKNOWN").to_string())
                    .unwrap_or_else(|_| "UNKNOWN".to_string())
            }
            _ => "UNKNOWN".to_string(),
        };

        let address = symbol.address();
        let size = symbol.size();

        symbols.push(Symbol {
            name: name.clone(),
            address,
            size,
            symbol_type: sym_type.to_string(),
            binding: binding.to_string(),
            section,
        });

        if sym_type == "STT_FUNC" {
            let func = Function {
                name: name.clone(),
                address,
                size,
                parameters: Vec::new(),
                return_type: "".to_string(),
            };
            functions.push(func);
        }
    }

    // Relocate all .debug_* sections upfront
    let mut relocated_sections = HashMap::new();
    for section in elf_file.sections() {
        if let Ok(name) = section.name() {
            if name.starts_with(".debug_") {
                let relocated_data = load_and_relocate_section(&elf_file, name);
                relocated_sections.insert(name.to_string(), relocated_data);
            }
        }
    }

    // 2. Extract DWARF info using relocated sections
    let load_section = |id: gimli::SectionId| -> Result<gimli::EndianSlice<'_, gimli::RunTimeEndian>, gimli::Error> {
        let name = id.name();
        let data = match relocated_sections.get(name) {
            Some(data) => &data[..],
            None => {
                match elf_file.section_by_name(name) {
                    Some(ref section) => section.data().unwrap_or(&[]),
                    None => &[],
                }
            }
        };
        Ok(gimli::EndianSlice::new(data, gimli::RunTimeEndian::Little))
    };
    
    // Load DWARF safely. If there is no DWARF info or it's malformed, fall back to empty/default DWARF extraction
    let dwarf = match gimli::Dwarf::load(&load_section) {
        Ok(d) => d,
        Err(_) => {
            let output = serde_json::json!({
                "elf_path": elf_path,
                "elf_hash": elf_hash,
                "symbols": symbols,
                "functions": functions,
                "structures": HashMap::<String, Vec<Field>>::new(),
                "global_vars": HashMap::<String, String>::new(),
                "producer": "",
                "call_edges": call_edges,
                "data_refs": data_refs,
                "reference_info": reference_info,
                "inlined_functions": Vec::<InlinedCall>::new(),
                "cu_files": Vec::<String>::new(),
            });
            let json_str = serde_json::to_string(&output)
                .map_err(|err| pyo3::exceptions::PyValueError::new_err(err.to_string()))?;
            return Ok(json_str);
        }
    };

    let mut type_map = HashMap::new();
    let mut cu_headers = Vec::new();
    // DW_AT_producer of the first CU: consumers use it to detect the KI-01
    // corruption signature (zeroed strp offsets make every DWARF name read
    // .debug_str offset 0, which is typically this very string).
    let mut producer = String::new();
    // DW_AT_name of each CU (the translation unit's source file) — file
    // attribution for `.o` enrichment imports.
    let mut cu_files: Vec<String> = Vec::new();
    // Subprogram names by absolute .debug_info offset, so pass 2 can resolve
    // DW_AT_abstract_origin references from inlined-subroutine DIEs.
    let mut subprogram_names: HashMap<usize, String> = HashMap::new();

    // Pass 1: Build type cache and collect CU headers sequentially
    let mut units = dwarf.units();
    while let Some(header) = units.next().unwrap_or(None) {
        cu_headers.push(header);
        if let Ok(mut unit) = dwarf.unit(header) {
            let mut str_offsets_base = None;
            let mut addr_base = None;
            let mut loclists_base = None;
            let mut rnglists_base = None;
            {
                let mut entries = unit.entries();
                if let Ok(Some((_, entry))) = entries.next_dfs() {
                    if entry.tag() == gimli::DW_TAG_compile_unit {
                        if let Some(gimli::AttributeValue::DebugStrOffsetsBase(base)) = entry.attr_value(gimli::DW_AT_str_offsets_base).unwrap_or(None) {
                            str_offsets_base = Some(base);
                        }
                        if let Some(gimli::AttributeValue::DebugAddrBase(base)) = entry.attr_value(gimli::DW_AT_addr_base).unwrap_or(None) {
                            addr_base = Some(base);
                        }
                        if let Some(gimli::AttributeValue::DebugLocListsBase(base)) = entry.attr_value(gimli::DW_AT_loclists_base).unwrap_or(None) {
                            loclists_base = Some(base);
                        }
                        if let Some(gimli::AttributeValue::DebugRngListsBase(base)) = entry.attr_value(gimli::DW_AT_rnglists_base).unwrap_or(None) {
                            rnglists_base = Some(base);
                        }
                    }
                }
            }
            let header_size = if unit.header.format() == gimli::Format::Dwarf64 { 16 } else { 8 };
            if let Some(base) = str_offsets_base {
                unit.str_offsets_base = base;
            } else {
                unit.str_offsets_base = gimli::DebugStrOffsetsBase(header_size);
            }
            if let Some(base) = addr_base {
                unit.addr_base = base;
            }
            if let Some(base) = loclists_base {
                unit.loclists_base = base;
            }
            if let Some(base) = rnglists_base {
                unit.rnglists_base = base;
            }
            let mut entries = unit.entries();
            while let Ok(Some((_, entry))) = entries.next_dfs() {
                match entry.tag() {
                    gimli::DW_TAG_compile_unit => {
                        // Read after the unit bases are set so strx forms
                        // resolve; keep the first CU's producer only.
                        if producer.is_empty() {
                            if let Some(attr) = entry.attr_value(gimli::DW_AT_producer).unwrap_or(None) {
                                if let Ok(s) = dwarf.attr_string(&unit, attr) {
                                    producer = s.to_string_lossy().into_owned();
                                }
                            }
                        }
                        if let Some(name) = get_die_name(&dwarf, &unit, entry) {
                            cu_files.push(name);
                        }
                    }
                    gimli::DW_TAG_subprogram => {
                        if let Some(name) = get_die_name(&dwarf, &unit, entry) {
                            if let Some(abs) = entry.offset().to_debug_info_offset(&unit.header) {
                                subprogram_names.insert(abs.0, name);
                            }
                        }
                    }
                    gimli::DW_TAG_base_type |
                    gimli::DW_TAG_typedef |
                    gimli::DW_TAG_structure_type |
                    gimli::DW_TAG_class_type |
                    gimli::DW_TAG_union_type |
                    gimli::DW_TAG_pointer_type |
                    gimli::DW_TAG_const_type |
                    gimli::DW_TAG_volatile_type |
                    gimli::DW_TAG_array_type => {
                        let name = get_die_name(&dwarf, &unit, entry).unwrap_or_default();
                        let type_offset = get_absolute_type_offset(&unit, entry);
                        if let Some(abs_offset) = entry.offset().to_debug_info_offset(&unit.header) {
                            type_map.insert(abs_offset.0, TypeInfo {
                                tag: entry.tag(),
                                name,
                                type_offset,
                            });
                        }
                    }
                    _ => {}
                }
            }
        }
    }

    // Pass 2: Extract details in parallel across CUs using Rayon
    let cu_results: Vec<CUResult> = cu_headers.par_iter().map(|header| {
        let mut unit = match dwarf.unit(*header) {
            Ok(u) => u,
            Err(_) => return CUResult {
                func_params: HashMap::new(),
                structures: HashMap::new(),
                struct_by_offset: HashMap::new(),
                global_vars: HashMap::new(),
                typedefs: Vec::new(),
                inlined: HashSet::new(),
            }
        };
        let mut str_offsets_base = None;
        let mut addr_base = None;
        let mut loclists_base = None;
        let mut rnglists_base = None;
        {
            let mut entries = unit.entries();
            if let Ok(Some((_, entry))) = entries.next_dfs() {
                if entry.tag() == gimli::DW_TAG_compile_unit {
                    if let Some(gimli::AttributeValue::DebugStrOffsetsBase(base)) = entry.attr_value(gimli::DW_AT_str_offsets_base).unwrap_or(None) {
                        str_offsets_base = Some(base);
                    }
                    if let Some(gimli::AttributeValue::DebugAddrBase(base)) = entry.attr_value(gimli::DW_AT_addr_base).unwrap_or(None) {
                        addr_base = Some(base);
                    }
                    if let Some(gimli::AttributeValue::DebugLocListsBase(base)) = entry.attr_value(gimli::DW_AT_loclists_base).unwrap_or(None) {
                        loclists_base = Some(base);
                    }
                    if let Some(gimli::AttributeValue::DebugRngListsBase(base)) = entry.attr_value(gimli::DW_AT_rnglists_base).unwrap_or(None) {
                        rnglists_base = Some(base);
                    }
                }
            }
        }
        let header_size = if unit.header.format() == gimli::Format::Dwarf64 { 16 } else { 8 };
        if let Some(base) = str_offsets_base {
            unit.str_offsets_base = base;
        } else {
            unit.str_offsets_base = gimli::DebugStrOffsetsBase(header_size);
        }
        if let Some(base) = addr_base {
            unit.addr_base = base;
        }
        if let Some(base) = loclists_base {
            unit.loclists_base = base;
        }
        if let Some(base) = rnglists_base {
            unit.rnglists_base = base;
        }
        let mut entries = unit.entries();
        let mut res = CUResult {
            func_params: HashMap::new(),
            structures: HashMap::new(),
            struct_by_offset: HashMap::new(),
            global_vars: HashMap::new(),
            typedefs: Vec::new(),
            inlined: HashSet::new(),
        };

        let mut depth = 0;

        // DFS State variables
        let mut current_func_name: Option<String> = None;
        let mut current_func_depth = 0;
        let mut current_func_params = Vec::new();

        let mut current_struct_offset: Option<usize> = None;
        let mut current_struct_name: Option<String> = None;
        let mut current_struct_depth = 0;
        let mut current_struct_fields = Vec::new();

        while let Ok(Some((depth_delta, entry))) = entries.next_dfs() {
            depth += depth_delta;

            // Check state exits first (when depth ascends back to or above parent depth)
            if let Some(ref name) = current_func_name {
                if depth <= current_func_depth {
                    res.func_params.insert(name.clone(), std::mem::take(&mut current_func_params));
                    current_func_name = None;
                }
            }
            if let Some(sd) = current_struct_offset {
                if depth <= current_struct_depth {
                    let fields = std::mem::take(&mut current_struct_fields);
                    res.struct_by_offset.insert(sd, fields.clone());
                    if let Some(ref name) = current_struct_name {
                        res.structures.insert(name.clone(), fields);
                    }
                    current_struct_offset = None;
                    current_struct_name = None;
                }
            }

            // Process based on state
            if current_func_name.is_some() {
                if entry.tag() == gimli::DW_TAG_formal_parameter {
                    let p_name = get_die_name(&dwarf, &unit, entry).unwrap_or_default();
                    if !p_name.is_empty() {
                        let mut p_type = "unknown".to_string();
                        if let Some(t_offset) = get_absolute_type_offset(&unit, entry) {
                            p_type = resolve_type_name(t_offset, &type_map);
                        }
                        let mut param_map = HashMap::new();
                        param_map.insert("name".to_string(), p_name);
                        param_map.insert("type".to_string(), p_type);
                        current_func_params.push(param_map);
                    }
                } else if entry.tag() == gimli::DW_TAG_inlined_subroutine {
                    // A function body pasted into this one by the optimizer:
                    // the callee has no call instruction (invisible to
                    // disassembly) and possibly no symbol at all. Resolve the
                    // abstract origin to its subprogram name (pass-1 map).
                    let origin = get_abstract_origin_offset(&unit, entry)
                        .and_then(|o| subprogram_names.get(&o));
                    if let (Some(callee), Some(caller)) = (origin, current_func_name.as_ref()) {
                        res.inlined.insert(InlinedCall {
                            name: callee.clone(),
                            caller: caller.clone(),
                        });
                    }
                }
            } else if current_struct_offset.is_some() {
                if entry.tag() == gimli::DW_TAG_member {
                    let f_name = get_die_name(&dwarf, &unit, entry).unwrap_or_else(|| "<anonymous>".to_string());
                    let mut f_type = "unknown".to_string();
                    if let Some(t_offset) = get_absolute_type_offset(&unit, entry) {
                        f_type = resolve_type_name(t_offset, &type_map);
                    }
                    current_struct_fields.push(Field { name: f_name, field_type: f_type });
                } else if entry.tag() == gimli::DW_TAG_inheritance {
                    let mut f_type = "unknown".to_string();
                    if let Some(t_offset) = get_absolute_type_offset(&unit, entry) {
                        f_type = resolve_type_name(t_offset, &type_map);
                    }
                    current_struct_fields.push(Field { name: "<base>".to_string(), field_type: f_type });
                }
            } else {
                // Neutral state: scan for declarations
                if entry.tag() == gimli::DW_TAG_subprogram {
                    let name = get_die_name(&dwarf, &unit, entry).unwrap_or_default();
                    if !name.is_empty() {
                        current_func_name = Some(name);
                        current_func_depth = depth;
                        current_func_params.clear();
                    }
                } else if entry.tag() == gimli::DW_TAG_structure_type ||
                           entry.tag() == gimli::DW_TAG_class_type ||
                           entry.tag() == gimli::DW_TAG_union_type {
                    
                    if let Some(gimli::AttributeValue::Flag(true)) = entry.attr_value(gimli::DW_AT_declaration).unwrap_or(None) {
                        continue;
                    }

                    let s_name = get_die_name(&dwarf, &unit, entry).unwrap_or_default();
                    if let Some(abs_offset) = entry.offset().to_debug_info_offset(&unit.header) {
                        current_struct_offset = Some(abs_offset.0);
                        current_struct_name = if s_name.is_empty() { None } else { Some(s_name) };
                        current_struct_depth = depth;
                        current_struct_fields.clear();
                    }
                } else if entry.tag() == gimli::DW_TAG_typedef {
                    let name = get_die_name(&dwarf, &unit, entry).unwrap_or_default();
                    let type_offset = get_absolute_type_offset(&unit, entry);
                    if !name.is_empty() && type_offset.is_some() {
                        res.typedefs.push(Typedef { name, type_offset });
                    }
                } else if entry.tag() == gimli::DW_TAG_variable {
                    if depth == 1 {
                        let name = get_die_name(&dwarf, &unit, entry).unwrap_or_default();
                        if !name.is_empty() {
                            let mut v_type = "unknown".to_string();
                            if let Some(t_offset) = get_absolute_type_offset(&unit, entry) {
                                v_type = resolve_type_name(t_offset, &type_map);
                            }
                            res.global_vars.insert(name, v_type);
                        }
                    }
                }
            }
        }

        // Handle EOF exits if we are still parsing a subprogram or struct at the end of the CU
        if let Some(ref name) = current_func_name {
            res.func_params.insert(name.clone(), current_func_params);
        }
        if let Some(sd) = current_struct_offset {
            let fields = current_struct_fields;
            res.struct_by_offset.insert(sd, fields.clone());
            if let Some(ref name) = current_struct_name {
                res.structures.insert(name.clone(), fields);
            }
        }

        res
    }).collect();

    // Merge parallel results
    let mut structures = HashMap::new();
    let mut struct_by_offset = HashMap::new();
    let mut global_vars = HashMap::new();
    let mut typedefs = Vec::new();
    let mut func_params_map = HashMap::new();
    let mut inlined_set: HashSet<InlinedCall> = HashSet::new();

    for r in cu_results {
        structures.extend(r.structures);
        struct_by_offset.extend(r.struct_by_offset);
        global_vars.extend(r.global_vars);
        typedefs.extend(r.typedefs);
        func_params_map.extend(r.func_params);
        inlined_set.extend(r.inlined);
    }
    let mut inlined_functions: Vec<InlinedCall> = inlined_set.into_iter().collect();
    inlined_functions.sort();

    // Populate function parameters in the sequential output list. DWARF names
    // are plain C names; toolchains that prefix symbols with "_" (Renesas
    // CC-RH / V850) need the fallback or no function would get parameters.
    for func in &mut functions {
        let params = func_params_map.get(&func.name).or_else(|| {
            func.name.strip_prefix('_').and_then(|plain| func_params_map.get(plain))
        });
        if let Some(params) = params {
            func.parameters = params.clone();
        }
    }

    // Typedef resolution pass (Resolving anonymous structures using offsets)
    for td in typedefs {
        let mut curr_offset = td.type_offset;
        let mut seen = HashSet::new();
        loop {
            if let Some(offset) = curr_offset {
                if seen.contains(&offset) { break; }
                seen.insert(offset);

                if let Some(t_info) = type_map.get(&offset) {
                    if t_info.tag == gimli::DW_TAG_const_type ||
                       t_info.tag == gimli::DW_TAG_volatile_type ||
                       t_info.tag == gimli::DW_TAG_typedef {
                        curr_offset = t_info.type_offset;
                    } else if t_info.tag == gimli::DW_TAG_structure_type ||
                              t_info.tag == gimli::DW_TAG_class_type ||
                              t_info.tag == gimli::DW_TAG_union_type {
                        if let Some(fields) = struct_by_offset.get(&offset) {
                            structures.insert(td.name.clone(), fields.clone());
                        }
                        break;
                    } else {
                        break;
                    }
                } else {
                    break;
                }
            } else {
                break;
            }
        }
    }

    // Serialize to JSON
    let output = serde_json::json!({
        "elf_path": elf_path,
        "elf_hash": elf_hash,
        "symbols": symbols,
        "functions": functions,
        "structures": structures,
        "global_vars": global_vars,
        "producer": producer,
        "call_edges": call_edges,
        "data_refs": data_refs,
        "reference_info": reference_info,
        "inlined_functions": inlined_functions,
        "cu_files": cu_files,
    });

    let json_str = serde_json::to_string(&output)
        .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("Failed to serialize JSON: {}", e)))?;
    Ok(json_str)
}

#[pymodule]
fn rust_elf_parser(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(parse_elf, m)?)?;
    m.add_function(wrap_pyfunction!(compute_md5, m)?)?;
    Ok(())
}
