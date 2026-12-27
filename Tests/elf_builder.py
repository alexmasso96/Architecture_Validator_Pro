"""
Builds small RH850 ELF files for the tests: no RH850 compiler is available, so
the objects a Green Hills or Renesas toolchain writes are put together here from
the documented encodings (V850E3 instruction set, ELF gABI).
"""
import struct

EM_V800, EM_V850, EM_CYGNUS_V850 = 36, 87, 0x9080
FUNC, OBJECT, NOTYPE, SECTION = 2, 1, 0, 3
GLOBAL, LOCAL = 1, 0
EXEC, ALLOC, WRITE = 4, 2, 1
R_22_PCREL, R_ABS32 = 2, 6


# --- instructions (halfwords, little endian) --------------------------------
def _hw(*values):
    return b"".join(struct.pack("<H", v & 0xFFFF) for v in values)


def jarl22(distance, reg2=31):
    """jarl disp22, lp — a call; reg2=0 makes it `jr disp22`, a jump."""
    return _hw((reg2 << 11) | 0x0780 | ((distance >> 16) & 0x3F), distance & 0xFFFE)


def jarl32(distance, reg1=31):
    return _hw(0x02E0 | reg1, distance & 0xFFFF, (distance >> 16) & 0xFFFF)


def mov32(value, reg1=10):
    return _hw(0x0620 | reg1, value & 0xFFFF, (value >> 16) & 0xFFFF)


NOP = _hw(0x0000)
RET = _hw(0x007F)                                   # jmp [lp]
ADD = _hw(0x5241)                                   # add 1, r10
LD_W = _hw((10 << 11) | 0x0720 | 4, 0x0001)         # ld.w disp16[gp], r10 — 4 bytes
LD_BU = _hw((10 << 11) | 0x0780 | 4, 0x0011)        # ld.bu: looks like jarl but for bit 16
PREPARE_IMM32 = _hw(0x0780, 0x001B, 0x0780, 0x0004) # prepare …, imm32: 8 bytes, a jarl inside


class Elf:
    def __init__(self, machine=EM_V850, relocatable=True):
        self.machine, self.relocatable = machine, relocatable
        self.sections, self.symbols = [], []

    def section(self, name, data=b"", flags=ALLOC | EXEC, addr=0):
        """Returns the section's index."""
        self.sections.append({"name": name, "data": data, "flags": flags, "addr": addr,
                              "relocs": []})
        return len(self.sections)

    def symbol(self, name, section=0, value=0, size=0, kind=FUNC, bind=GLOBAL):
        """``section`` 0: undefined. Returns a handle for reloc()."""
        self.symbols.append([name, section, value, size, kind, bind])
        return self.symbols[-1]

    def reloc(self, section, offset, symbol, addend=0, kind=R_22_PCREL):
        self.sections[section - 1]["relocs"].append((offset, symbol, addend, kind))

    def write(self, path):
        symbols = sorted(self.symbols, key=lambda s: s[5])       # locals first
        index = {id(s): n for n, s in enumerate(symbols, 1)}
        strtab, shstr = b"\0", b"\0"
        symtab = bytes(16)
        for name, sec, value, size, kind, bind in symbols:
            symtab += struct.pack("<IIIBBH", len(strtab) if name else 0, value, size,
                                  (bind << 4) | kind, 0, sec)
            if name:
                strtab += name.encode() + b"\0"
        n = len(self.sections)
        headers = [(b"", 0, 0, 0, b"", 0, 0, 0, 0)]
        for s in self.sections:
            headers.append((s["name"].encode(), 1, s["flags"], s["addr"], s["data"], 0, 0, 4, 0))
        relas = [(k, s) for k, s in enumerate(self.sections, 1) if s["relocs"]]
        symtab_at = n + len(relas) + 1
        for k, s in relas:
            data = b"".join(struct.pack("<IIi", off, (index[id(sym)] << 8) | kind, add)
                            for off, sym, add, kind in s["relocs"])
            headers.append((b".rela" + s["name"].encode(), 4, 0, 0, data, symtab_at, k, 4, 12))
        first_global = 1 + sum(1 for s in symbols if s[5] == LOCAL)
        headers.append((b".symtab", 2, 0, 0, symtab, symtab_at + 1, first_global, 4, 16))
        headers.append((b".strtab", 3, 0, 0, strtab, 0, 0, 1, 0))
        headers.append((b".shstrtab", 3, 0, 0, None, 0, 0, 1, 0))
        names = []
        for h in headers:
            names.append(len(shstr) if h[0] else 0)
            if h[0]:
                shstr += h[0] + b"\0"
        body, table = b"", b""
        for name_at, (_n, kind, flags, addr, data, link, info, align, ent) in zip(names, headers):
            data = shstr if data is None else data
            body += bytes(-len(body) % 4)
            table += struct.pack("<10I", name_at, kind, flags, addr, 52 + len(body) if kind else 0,
                                 len(data), link, info, align, ent)
            body += data
        body += bytes(-len(body) % 4)
        head = b"\x7fELF\x01\x01\x01" + bytes(9) + struct.pack(
            "<HHIIIIIHHHHHH", 1 if self.relocatable else 2, self.machine, 1, 0, 0,
            52 + len(body), 0, 52, 0, 0, 40, len(headers), len(headers) - 1)
        with open(path, "wb") as f:
            f.write(head + body + table)
        return str(path)
