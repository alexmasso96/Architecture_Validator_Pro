"""
ELF Parser Module
=================
Extracts symbols, functions, and parameters from ELF binary files.
Uses pyelftools library for low-level ELF file parsing.
"""

from typing import List, Dict, Optional, Set, Union, Generator
from dataclasses import dataclass, asdict
from pathlib import Path
import logging
import collections
import sys
import bisect
import json
import hashlib
import io
import os
import gc

try:
    from elftools.elf.elffile import ELFFile
    from elftools.elf.sections import SymbolTableSection
    from elftools.dwarf.descriptions import describe_form_class
except ImportError as e:
    raise ImportError(
        "pyelftools is required for ELF parsing. "
        "Install it with: pip install pyelftools"
    ) from e

try:
    import rust_elf_parser
    RUST_PARSER_AVAILABLE = True
    _RUST_IMPORT_ERROR = None
except ImportError as e:
    # Keep the reason: on Windows a bundled-but-unloadable .pyd raises
    # ImportError("DLL load failed…") — indistinguishable from "not bundled"
    # unless we surface the message (logged below, after logging is configured).
    RUST_PARSER_AVAILABLE = False
    _RUST_IMPORT_ERROR = str(e)


try:
    import capstone
    from capstone import (
        Cs, CS_ARCH_ARM, CS_MODE_THUMB, CS_MODE_ARM, 
        CS_ARCH_X86, CS_MODE_32, CS_MODE_64, 
        CS_ARCH_ARM64, 
        CS_ARCH_MIPS, CS_MODE_MIPS32,
        CS_ARCH_TRICORE, CS_MODE_TRICORE_162
    )
    CAPSTONE_AVAILABLE = True
except ImportError:
    CAPSTONE_AVAILABLE = False
    pass


#configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# The native Rust parser is the intended backend for ALL ELF imports; pyelftools
# is a much slower fallback that should never run in a correctly-built frozen
# app. A silent fallback already shipped once (work-machine log 2026-07-07:
# "Using the Python (pyelftools) parser"), so make the degradation loud enough
# to show up in crash.log / the worker console with the actual reason.
if not RUST_PARSER_AVAILABLE:
    logger.warning(
        "Native Rust ELF parser (rust_elf_parser) failed to import: %s — "
        "falling back to the much slower pyelftools backend for all ELF "
        "imports. In a frozen build this means the module was not bundled "
        "or its DLL failed to load (EDR/VC-runtime).", _RUST_IMPORT_ERROR)


def _forced_parser_backend() -> Optional[str]:
    """KI-02 (#5): ARCH_PARSER_BACKEND=python|rust forces an ELF backend.

    Debug aid: lets a user force the safe pyelftools backend (or insist on
    the native one) without rebuilding. Read per-call, not at import time,
    so it can be flipped between imports. Unknown values are ignored loudly.
    """
    val = os.environ.get("ARCH_PARSER_BACKEND", "").strip().lower()
    if not val:
        return None
    if val in ("python", "pyelftools"):
        return "pyelftools"
    if val in ("rust", "native", "rust_elf_parser"):
        return "rust_elf_parser"
    logger.warning(
        "Ignoring unknown ARCH_PARSER_BACKEND=%r (use 'python' or 'rust').", val)
    return None


# ---------------------------------------------------------------------------
# Compiler-internal symbol filtering
# ---------------------------------------------------------------------------
# Toolchains emit huge numbers of assembler labels (".L123", ".LANCHOR0", ".LC0")
# and compiler/runtime internals ("_start", "__aeabi_*", "_GLOBAL__*"). On a real
# firmware ELF these dwarf the genuine functions (e.g. ~319k ".L*" labels vs ~12k
# real functions) and are NEVER architecture ports — they only add noise to the
# Code Map function selector and slow indexing/code-map builds by ~30x.
#
# They are dropped from the *function* set by default. Flip COMPILER_INTERNALS to
# True (in source) if you ever need them back; symbol matching is unaffected because
# real architecture ports never resolve to these names.
COMPILER_INTERNALS = False


def is_compiler_internal(name: str) -> bool:
    """True for assembler labels / compiler-internal symbol names."""
    if not name:
        return True
    # Assembler/local labels: ".L*", ".LANCHOR*", ".LC*", ".text", ...
    if name.startswith('.'):
        return True
    # Compiler/runtime internals: "_start", "__aeabi_*", "_GLOBAL__*", "_u8", ...
    if name.startswith('_'):
        return True
    return False


# ---------------------------------------------------------------------------
# Leading-underscore symbol convention
# ---------------------------------------------------------------------------
# Some embedded toolchains — notably Renesas CC-RH / NEC V850 for RH850 —
# prefix EVERY C symbol with "_" in the ELF symbol table (`Bms_Init` → `_Bms_Init`)
# while the DWARF debug info keeps the plain C name. Left alone, the "_" makes
# every function look compiler-internal (dropped by keep_function_name), the
# DWARF parameter join misses, and nothing matches the architecture's C names.
# Detected per file; when present, ONE leading "_" is stripped from symbol
# names so everything downstream sees the C names.
LEADING_UNDERSCORE_MIN_RATIO = 0.9
LEADING_UNDERSCORE_MIN_FUNCS = 3


def uses_leading_underscore(func_names) -> bool:
    """True when (nearly) all defined function symbols start with '_' — the
    signature of a leading-underscore toolchain. Ordinary ELFs have only a few
    (``_start``, ``__aeabi_*``…)."""
    names = [n for n in func_names if n]
    if len(names) < LEADING_UNDERSCORE_MIN_FUNCS:
        return False
    under = sum(1 for n in names if n.startswith("_"))
    return under / len(names) >= LEADING_UNDERSCORE_MIN_RATIO


def strip_leading_underscore(name: str) -> str:
    return name[1:] if name and name.startswith("_") and len(name) > 1 else name


def defined_functions(data: dict) -> List[str]:
    """The function symbols a parsed file defines itself."""
    return [s.get("name", "") for s in data.get("symbols") or []
            if s.get("symbol_type") == "STT_FUNC"
            and s.get("section") not in ("UNDEF", "ABS", "", None)]


def has_symbol_prefix(defined, known_functions=()) -> bool:
    """Whether a set of object files comes from a leading-underscore toolchain.
    With only a few functions to go by, the release's own function names decide:
    '_Foo' is Foo when the release has a Foo and no _Foo."""
    if uses_leading_underscore(defined):
        return True
    known = set(known_functions)
    under = [n for n in defined if n.startswith("_") and n not in known]
    return bool(under) and sum(1 for n in under if n[1:] in known) * 2 > len(under)


def normalize_native_output(data: dict) -> bool:
    """Apply the leading-underscore normalization to rust_elf_parser JSON in
    place (symbols, functions, call edges, data references). Returns True when names were
    rewritten; records it as ``data["symbol_prefix_stripped"]``. DWARF-derived
    names (structures, globals, inlined functions) are already plain."""
    if not uses_leading_underscore(defined_functions(data)):
        return False
    for s in data.get("symbols") or []:
        s["name"] = strip_leading_underscore(s.get("name", ""))
    for f in data.get("functions") or []:
        f["name"] = strip_leading_underscore(f.get("name", ""))
    for e in (data.get("call_edges") or []) + (data.get("data_refs") or []):
        e["from"] = strip_leading_underscore(e.get("from", ""))
        e["to"] = strip_leading_underscore(e.get("to", ""))
    data["symbol_prefix_stripped"] = "_"
    logger.info("Leading-underscore symbol convention detected (e.g. Renesas "
                "CC-RH): stripped one '_' from symbol names.")
    return True


def image_calls(path, elf_hash: Optional[str] = None) -> Optional[set]:
    """(caller, callee) of every direct call in a linked RH850 image, read from
    its instructions by the native parser. Empty for other processors, whose
    calls come from Capstone (extract_subcalls). None when the file can't be
    read, or isn't the one with ``elf_hash``: a later build at the same place has
    other calls."""
    if not RUST_PARSER_AVAILABLE:
        return set()
    if not path or not os.path.isfile(str(path)):
        return None
    try:
        data = json.loads(rust_elf_parser.parse_elf(str(path)))
    except Exception as e:  # noqa: BLE001
        logger.warning("Couldn't read the calls of %s: %s", path, e)
        return None
    if elf_hash and data.get("elf_hash") != elf_hash:
        return None
    if (data.get("reference_info") or {}).get("relocatable", True):
        return set()
    normalize_native_output(data)
    return {(e["from"], e["to"]) for e in data.get("call_edges") or []}


def keep_function_name(name: str) -> bool:
    """Whether a function symbol should be kept in the Code Map function set.

    Honors the COMPILER_INTERNALS switch so the filter is a single, source-level
    decision applied consistently across every parser backend and DB-insert path.
    """
    if COMPILER_INTERNALS:
        return True
    return not is_compiler_internal(name)


@dataclass
class Symbol:
    """Represents a symbol extracted from an ELF file."""
    __slots__ = ['name', 'address', 'size', 'symbol_type', 'binding', 'section']
    name: str
    address: int
    size: int
    symbol_type: str #FUNC, OBJECT, NOTYPE, etc.
    binding: str
    section: str

    def __str__(self):
        return (f"Symbol(name='{self.name}', type={self.symbol_type}, "
                f"bindings={self.binding}, addr=0x{self.address:08x}, size = {self.size})")


@dataclass
class Function:
    """Represents a function extracted from an ELF file."""
    __slots__ = ['name', 'address', 'size', 'parameters', 'return_type']
    name: str
    address: int
    size: int
    parameters: List[Dict[str, str]] # List of {'name': str, 'type': str}
    return_type: Optional[str]

    def __init__(self, name: str, address: int, size: int, parameters: List[Dict[str, str]], return_type: Optional[str] = None):
        self.name = name
        self.address = address
        self.size = size
        self.parameters = parameters
        self.return_type = return_type

    def __str__(self):
        params_str = []
        for p in self.parameters:
            if isinstance(p, dict):
                params_str.append(f"{p['name']}: {p.get('type', 'unknown')}")
            else:
                params_str.append(str(p))
        params = ', '.join(params_str) if params_str else 'void'
        return f"Function(name='{self.name}', params=[{params}], addr=0x{self.address:08x}, size={self.size})"


class ELFParser:
    """
    Parser for ELF binary files to extract symbols and functions.
    Supports two modes:
      - In-memory mode (legacy): symbols/functions lists populated as before.
      - DB mode: data streamed directly to SQLite; lists stay empty after flush.
    """

    def __init__(self, elf_path: str = None):
        self.elf_path = Path(elf_path) if elf_path else None
        self.stream = None
        self.elf_file = None
        self.symbols: List[Symbol] = []
        self.functions: List[Function] = []
        self.structures: Dict[str, List[Dict[str, str]]] = {}
        self.global_vars_dwarf: Dict[str, str] = {}

        self._func_addr_map: Dict[int, Function] = {}
        self._sorted_func_addrs: List[int] = []
        self._machine_arch: Optional[str] = None
        self.md5_hash = None
        self.parser_backend = "pyelftools"
        # Leading-underscore symbol convention (Renesas CC-RH style): None until
        # determined for the loaded file; True → names were stripped of one "_".
        self.symbol_prefix_stripped: Optional[bool] = None

        # DB-backed mode (set after flush_to_db or load_from_db)
        self._db = None
        self._active_elf_hash: Optional[str] = None

    def load_elf(self, elf_path: str):
        """Loads and parses an ELF file."""
        self.elf_path = Path(elf_path)
        self.symbol_prefix_stripped = None
        
        # Bypass existence/validation in test mode if file is missing or invalid (Feature 6)
        if getattr(self, 'test_mode', False):
            if not self.elf_path.exists():
                self.md5_hash = "DUMMY_HASH_FOR_TEST_MODE"
                self.symbols = []
                self.functions = []
                self.structures = {}
                return
            
        if not self.elf_path.exists():
            raise FileNotFoundError(f"ELF file not found: {elf_path}")

        # Backend choice: native by default, overridable via ARCH_PARSER_BACKEND.
        forced = _forced_parser_backend()
        if forced == "pyelftools":
            logger.info("ARCH_PARSER_BACKEND override: forcing the pyelftools backend.")
        elif forced == "rust_elf_parser" and not RUST_PARSER_AVAILABLE:
            logger.warning(
                "ARCH_PARSER_BACKEND requested the native backend, but "
                "rust_elf_parser is not importable — using pyelftools.")

        # Try native hashing first if available (skipped entirely when the
        # override forces python, so a debug run never touches the native module).
        self.parser_backend = "pyelftools"  # default
        if RUST_PARSER_AVAILABLE and forced != "pyelftools":
            try:
                self.md5_hash = rust_elf_parser.compute_md5(str(self.elf_path))
                self.parser_backend = "rust_elf_parser"
                return
            except Exception as e:
                logger.warning(f"Native MD5 compute failed: {e}. Falling back to Python backend.")
                self.parser_backend = "pyelftools"

        try:
            # Read the whole file into memory ONCE, then both hash it and parse
            # it from that in-memory buffer.
            with open(self.elf_path, 'rb') as f:
                data = f.read()
            self.md5_hash = hashlib.md5(data).hexdigest()
        except Exception as e:
            if getattr(self, 'test_mode', False):
                self.md5_hash = "DUMMY_HASH_FOR_TEST_MODE"
                self.symbols = []
                self.functions = []
                self.structures = {}
                return
            raise e

        try:
            self.stream = io.BytesIO(data)
            self._load_elf_file()
        except Exception as e:
            self.close()
            if getattr(self, 'test_mode', False):
                # Ignore validation errors
                self.symbols = []
                self.functions = []
                self.structures = {}
                return
            raise e

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def close(self):
        """Closes the open file stream."""
        self.elf_file = None
        if self.stream:
            self.stream.close()
            self.stream = None
        # Clear large lists to free memory
        self.symbols = []
        self.functions = []
        self.structures = {}
        self.global_vars_dwarf = {}
        self._func_addr_map = {}
        self._sorted_func_addrs = []
        gc.collect()

    def _calculate_md5(self):
        """Calculates MD5 hash of the ELF file."""
        # 4 MB chunks (not 4 KB): on EDR-protected machines each read() is an
        # intercepted syscall, so a small chunk size turned a 50 MB hash into
        # thousands of scanned reads. Kept for any caller outside load_elf, which
        # now hashes the already-in-memory buffer directly.
        hash_md5 = hashlib.md5()
        with open(self.elf_path, "rb") as f:
            for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()

    def _open_elf_stream(self) -> "io.BytesIO":
        """Return an in-memory stream of the ELF file.

        Used wherever the ELF must be (re)opened for pyelftools/Capstone. Reading
        the file once into a BytesIO means all subsequent seeks/reads hit RAM
        instead of an OS file handle — see load_elf for why that matters on
        endpoint-security machines.
        """
        with open(self.elf_path, 'rb') as f:
            return io.BytesIO(f.read())

    def _load_elf_file(self):
        """Load and validate the ELF file."""
        try:
            self.stream.seek(0)
            self.elf_file = ELFFile(self.stream)
            if not self.elf_file:
                raise ValueError(f"Invalid ELF file: {self.elf_path}")
            self._machine_arch = self.elf_file.get_machine_arch()
            logger.info(f"Successfully loaded ELF file: {self.elf_path}")
            logger.info(f"ELF Architecture {self._machine_arch}")
        except Exception as e:
            if getattr(self, 'test_mode', False):
                return
            raise ValueError(f"Failed to load ELF file: {e}") from e

    def save_cache(self, cache_path: str):
        """Saves parsed data to a JSON cache file."""
        try:
            # Convert objects to dicts for JSON serialization
            # We do this generator-style to avoid creating a massive list of dicts in memory
            
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            
            with open(cache_path, 'w') as f:
                # Manually construct JSON to stream data
                f.write('{\n')
                f.write(f'  "elf_path": "{str(self.elf_path)}",\n')
                f.write(f'  "elf_hash": "{self.md5_hash}",\n')
                
                f.write('  "symbols": [\n')
                for i, s in enumerate(self.symbols):
                    json_str = json.dumps(asdict(s))
                    f.write('    ' + json_str + (',' if i < len(self.symbols) - 1 else '') + '\n')
                f.write('  ],\n')

                f.write('  "functions": [\n')
                for i, func in enumerate(self.functions):
                    # Manual serialization for Function because of __slots__ and potential complexity
                    func_dict = {
                        'name': func.name,
                        'address': func.address,
                        'size': func.size,
                        'parameters': func.parameters,
                        'return_type': func.return_type
                    }
                    json_str = json.dumps(func_dict)
                    f.write('    ' + json_str + (',' if i < len(self.functions) - 1 else '') + '\n')
                f.write('  ],\n')

                f.write(f'  "structures": {json.dumps(self.structures)},\n')
                f.write(f'  "global_vars": {json.dumps(self.global_vars_dwarf)}\n')
                f.write('}')
                
            logger.info(f"Cache saved to {cache_path}")
        except Exception as e:
            logger.error(f"Failed to save cache: {e}")

    def load_cache(self, cache_path: str) -> bool:
        """Loads parsed data from a JSON cache file."""
        if not os.path.exists(cache_path):
            return False
            
        try:
            with open(cache_path, 'r') as f:
                data = json.load(f)
            
            if "database" in data:
                data = data["database"]

            self.elf_path = Path(data.get("elf_path", ""))
            self.md5_hash = data.get("elf_hash")
            
            # Clear existing data before loading
            self.symbols = []
            self.functions = []
            
            self.symbols = [Symbol(**s) for s in data["symbols"]]
            self.functions = [Function(**f) for f in data["functions"]
                              if keep_function_name(f.get("name", ""))]
            self.structures = data["structures"]
            self.global_vars_dwarf = data["global_vars"]
            
            # We need to open the ELF file for Capstone/disassembly to work later
            if self.elf_path and self.elf_path.exists():
                try:
                    self.stream = self._open_elf_stream()
                    self._load_elf_file()
                except Exception as e:
                    logger.warning(f"Could not open original ELF file {self.elf_path}: {e}. Disassembly will not work.")
            
            self._build_function_address_map()
            logger.info("Loaded data from cache.")
            return True
        except Exception as e:
            logger.warning(f"Failed to load cache: {e}")
            return False

    def _normalize_address(self, address: int) -> int:
        """Normalizes an address for lookup, e.g., removing Thumb bit for ARM."""
        arch = self._machine_arch
        if not arch and self.elf_file:
            arch = self.elf_file.get_machine_arch()
            self._machine_arch = arch
        if arch == 'ARM':
            return address & ~1
        return address

    def _ensure_elf_file_open(self) -> bool:
        """Reopen the ELF lazily for operations that need section bytes/disassembly."""
        if self.elf_file:
            return True
        if not self.elf_path or not self.elf_path.exists():
            return False
        self.stream = self._open_elf_stream()
        self._load_elf_file()
        return self.elf_file is not None

    def _build_function_address_map(self):
        """Builds a map of function start addresses for quick lookups."""
        if not self.functions and not self.symbols:
             return

        self._func_addr_map = {self._normalize_address(f.address): f for f in self.functions}
        self._sorted_func_addrs = sorted(self._func_addr_map.keys())

    def extract_all(self):
        """Runs all extraction methods."""
        if RUST_PARSER_AVAILABLE and self.parser_backend == "rust_elf_parser":
            if self._try_native_extract():
                return

        # Consume generators into lists for storage
        if not self.symbols:
            self.symbols = list(self._generate_symbols())
        
        if not self.functions:
            self.functions = list(self._generate_functions())
            
        self.extract_function_parameters()
        self.extract_structures()
        self.extract_dwarf_variables()
        self._build_function_address_map()
        
        # Force GC
        gc.collect()

    def _try_native_extract(self) -> bool:
        if not RUST_PARSER_AVAILABLE:
            return False
        try:
            json_str = rust_elf_parser.parse_elf(str(self.elf_path))
            data = json.loads(json_str)
            self.symbol_prefix_stripped = normalize_native_output(data)
            if not self._native_result_is_sane(data):
                logger.warning(
                    "Native parser output for %s failed the sanity check "
                    "(KI-01 ET_REL corruption signature) — discarding it and "
                    "falling back to pyelftools.", self.elf_path)
                return self._fallback_to_pyelftools()
            self._map_native_json(data)
            return True
        except Exception as e:
            logger.warning(f"Native extraction failed: {e}. Falling back to Python parser.")
            return self._fallback_to_pyelftools()

    def _fallback_to_pyelftools(self) -> bool:
        """Switch this parser to the pyelftools backend and load the stream."""
        self.parser_backend = "pyelftools"
        try:
            with open(self.elf_path, 'rb') as f:
                raw_data = f.read()
            self.stream = io.BytesIO(raw_data)
            self._load_elf_file()
        except Exception as e2:
            logger.error(f"Failed to open ELF file for fallback parser: {e2}")
        return False

    @staticmethod
    def _native_result_is_sane(data: dict) -> bool:
        """Detect the KI-01 corruption signature in native parser output.

        Mishandled REL (implicit-addend) relocations zero every DWARF strp
        offset, so all names read .debug_str offset 0 — the producer string.
        Two observable symptoms: (a) every struct "name" equals the producer;
        (b) the symtab→DWARF name join misses, so no function has parameters
        even though symbols exist.

        The "producer" JSON field ships in the same native-module version as
        the relocation fix, so its *absence* means a stale pre-fix module —
        the one realistic source of corrupt output. For those, symptom (a) is
        matched structurally (a DWARF name collapsed to a compiler banner is
        never a valid C identifier), and symptom (b) applies unconditionally.
        A fixed module that found no DWARF at all (producer == "") is
        accepted as-is: there is nothing the checks could say.
        """
        structures = data.get("structures") or {}
        functions = data.get("functions") or []
        symbols = data.get("symbols") or []

        if "producer" in data:
            producer = (data.get("producer") or "").strip()
            if not producer:
                return True
            if structures and all(name == producer for name in structures):
                return False
        else:
            # Pre-fix module: no producer to compare against, so use the
            # structural version of symptom (a) — every struct name collapsed
            # to the same non-identifier string (compiler banners contain
            # spaces; C struct names cannot).
            if structures and all(" " in name for name in structures):
                return False

        if symbols and functions and not any(f.get("parameters") for f in functions):
            return False
        return True

    def _map_native_json(self, data: dict):
        self.md5_hash = data.get("elf_hash", self.md5_hash)
        
        self.symbols = []
        for s in data.get("symbols", []):
            self.symbols.append(Symbol(
                name=s["name"],
                address=s["address"],
                size=s["size"],
                symbol_type=s["symbol_type"],
                binding=s["binding"],
                section=s["section"]
            ))
            
        self.functions = []
        for f in data.get("functions", []):
            if not keep_function_name(f.get("name", "")):
                continue
            self.functions.append(Function(
                name=f["name"],
                address=f["address"],
                size=f["size"],
                parameters=f.get("parameters", []),
                return_type=f.get("return_type")
            ))
            
        self.structures = data.get("structures", {})
        self.global_vars_dwarf = data.get("global_vars", {})
        
        self._build_function_address_map()

    def _generate_symbols(self) -> Generator[Symbol, None, None]:
        """Generator that yields symbols one by one."""
        if not self.elf_file:
            return
        logger.info("Extracting symbols from ELF file")
        elffile = self.elf_file
        strip = self._detect_leading_underscore()
        for section in elffile.iter_sections():
            if isinstance(section, SymbolTableSection):
                for symbol in section.iter_symbols():
                    if not symbol.name: continue
                    if symbol['st_shndx'] == 'SHN_UNDEF': section_name = 'UNDEF'
                    elif symbol['st_shndx'] == 'SHN_ABS': section_name = 'ABS'
                    else:
                        try: section_name = elffile.get_section(symbol['st_shndx']).name
                        except: section_name = 'UNKNOWN'
                    
                    yield Symbol(
                        name=(strip_leading_underscore(symbol.name) if strip
                              else symbol.name),
                        address=symbol['st_value'], size=symbol['st_size'],
                        symbol_type=symbol['st_info']['type'], binding=symbol['st_info']['bind'],
                        section=section_name
                    )

    def _detect_leading_underscore(self) -> bool:
        """Python-backend twin of normalize_native_output: one pass over the
        symbol table's defined functions (cached per file)."""
        if self.symbol_prefix_stripped is not None:
            return self.symbol_prefix_stripped
        names = []
        for section in self.elf_file.iter_sections():
            if isinstance(section, SymbolTableSection):
                for sym in section.iter_symbols():
                    if (sym.name and sym['st_info']['type'] == 'STT_FUNC'
                            and sym['st_shndx'] not in ('SHN_UNDEF', 'SHN_ABS')):
                        names.append(sym.name)
        self.symbol_prefix_stripped = uses_leading_underscore(names)
        if self.symbol_prefix_stripped:
            logger.info("Leading-underscore symbol convention detected (e.g. "
                        "Renesas CC-RH): stripped one '_' from symbol names.")
        return self.symbol_prefix_stripped

    def extract_symbols(self):
        """Public method to populate symbols list."""
        if self.symbols: return self.symbols
        if RUST_PARSER_AVAILABLE and self.parser_backend == "rust_elf_parser":
            if self._try_native_extract():
                return self.symbols
        self.symbols = list(self._generate_symbols())
        return self.symbols

    def _generate_functions(self) -> Generator[Function, None, None]:
        """Generator that yields functions one by one."""
        if not self.symbols:
            self.symbols = list(self._generate_symbols())
            
        logger.info("Filtering function symbols...")
        for symbol in self.symbols:
            if symbol.symbol_type == 'STT_FUNC' and keep_function_name(symbol.name):
                yield Function(
                    name=symbol.name, address=symbol.address, size=symbol.size, parameters=[]
                )

    def extract_functions(self) -> List[Function]:
        """Public method to populate functions list."""
        if self.functions: return self.functions
        if RUST_PARSER_AVAILABLE and self.parser_backend == "rust_elf_parser":
            if self._try_native_extract():
                return self.functions
        self.functions = list(self._generate_functions())
        return self.functions

    def _get_die_from_attribute(self, die, attribute_name):
        if attribute_name not in die.attributes: return None
        attr = die.attributes[attribute_name]
        offset = attr.value
        if hasattr(attr, 'form') and attr.form in ('DW_FORM_ref1', 'DW_FORM_ref2', 'DW_FORM_ref4', 'DW_FORM_ref8', 'DW_FORM_ref_udata'):
             offset += die.cu.cu_offset
        try: return die.cu.dwarfinfo.get_DIE_from_refaddr(offset)
        except: return None

    def _get_type_name(self, type_die) -> str:
        try:
            if not type_die: return "unknown"
            tag = type_die.tag
            name = type_die.attributes['DW_AT_name'].value.decode('utf-8', errors='replace') if 'DW_AT_name' in type_die.attributes else None
            
            if tag == 'DW_TAG_base_type': return name or 'void'
            elif tag == 'DW_TAG_typedef': return name or 'typedef'
            elif tag == 'DW_TAG_structure_type': return f"struct {name}" if name else "struct <anon>"
            elif tag == 'DW_TAG_pointer_type':
                inner = self._get_die_from_attribute(type_die, 'DW_AT_type')
                return f"{self._get_type_name(inner)}*" if inner else "void*"
            elif tag == 'DW_TAG_const_type':
                inner = self._get_die_from_attribute(type_die, 'DW_AT_type')
                return f"const {self._get_type_name(inner)}" if inner else "const void"
            elif tag == 'DW_TAG_volatile_type':
                inner = self._get_die_from_attribute(type_die, 'DW_AT_type')
                return f"volatile {self._get_type_name(inner)}" if inner else "volatile void"
            elif tag == 'DW_TAG_array_type':
                 inner = self._get_die_from_attribute(type_die, 'DW_AT_type')
                 return f"{self._get_type_name(inner)}[]" if inner else "array"
            return name or "unknown"
        except: return "unknown"

    def extract_function_parameters(self) -> None:
        if not self.elf_file or not self.elf_file.has_dwarf_info(): return
        dwarfinfo = self.elf_file.get_dwarf_info()
        func_map = {f.name: f for f in self.functions}
        for CU in dwarfinfo.iter_CUs():
            for DIE in CU.iter_DIEs():
                if DIE.tag == 'DW_TAG_subprogram' and 'DW_AT_name' in DIE.attributes:
                    try:
                        func_name = DIE.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                        if func_name in func_map:
                            params = []
                            for child in DIE.iter_children():
                                if child.tag == 'DW_TAG_formal_parameter' and 'DW_AT_name' in child.attributes:
                                    p_name = child.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                                    p_type = "unknown"
                                    t_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                    if t_die: p_type = self._get_type_name(t_die)
                                    params.append({'name': p_name, 'type': p_type})
                            func_map[func_name].parameters = params
                    except: pass

    def extract_structures(self) -> Dict[str, List[Dict[str, str]]]:
        if self.structures: return self.structures
        if RUST_PARSER_AVAILABLE and self.parser_backend == "rust_elf_parser":
            if self._try_native_extract():
                return self.structures
        if not self.elf_file or not self.elf_file.has_dwarf_info(): return {}
        logger.info("Extracting structures from DWARF info...")
        # Fix B: store only scalars — not DIE objects — so the reference chain
        # typedef-list → DIE → CU → raw byte buffer is broken and CU objects can
        # be GC'd by Python's reference counter after each CU is iterated.
        # Format: {'name': str, 'type_offset': int}  (type_offset is absolute)
        typedefs = []
        try:
            dwarfinfo = self.elf_file.get_dwarf_info()
            for CU in dwarfinfo.iter_CUs():
                for DIE in CU.iter_DIEs():
                    if DIE.tag in ('DW_TAG_structure_type', 'DW_TAG_class_type', 'DW_TAG_union_type'):
                        if 'DW_AT_declaration' in DIE.attributes and DIE.attributes['DW_AT_declaration'].value: continue
                        s_name = None
                        if 'DW_AT_name' in DIE.attributes: s_name = DIE.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                        elif 'DW_AT_specification' in DIE.attributes:
                            spec = self._get_die_from_attribute(DIE, 'DW_AT_specification')
                            if spec and 'DW_AT_name' in spec.attributes: s_name = spec.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')

                        if s_name:
                            fields = []
                            for child in DIE.iter_children():
                                if child.tag in ('DW_TAG_member', 'DW_TAG_field'):
                                    f_name = child.attributes['DW_AT_name'].value.decode('utf-8', errors='replace') if 'DW_AT_name' in child.attributes else "<anonymous>"
                                    f_type = "unknown"
                                    t_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                    if t_die: f_type = self._get_type_name(t_die)
                                    fields.append({'name': f_name, 'type': f_type})
                                elif child.tag == 'DW_TAG_inheritance':
                                    t_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                    if t_die: fields.append({'name': '<base>', 'type': self._get_type_name(t_die)})
                            if fields or s_name not in self.structures: self.structures[s_name] = fields
                    elif DIE.tag == 'DW_TAG_typedef':
                        if 'DW_AT_name' not in DIE.attributes or 'DW_AT_type' not in DIE.attributes:
                            continue
                        td_name = DIE.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                        attr = DIE.attributes['DW_AT_type']
                        abs_offset = attr.value
                        if hasattr(attr, 'form') and attr.form in (
                            'DW_FORM_ref1', 'DW_FORM_ref2', 'DW_FORM_ref4',
                            'DW_FORM_ref8', 'DW_FORM_ref_udata',
                        ):
                            abs_offset += CU.cu_offset
                        typedefs.append({'name': td_name, 'type_offset': abs_offset})

            # Typedef resolution pass — dwarfinfo._CU_cache still holds all CUs
            # so get_DIE_from_refaddr() works without needing the DIE objects.
            for td in typedefs:
                td_name = td['name']
                try:
                    t_die = dwarfinfo.get_DIE_from_refaddr(td['type_offset'])
                    seen = set()
                    while t_die and t_die.offset not in seen:
                        seen.add(t_die.offset)
                        if t_die.tag in ('DW_TAG_const_type', 'DW_TAG_volatile_type', 'DW_TAG_typedef'): t_die = self._get_die_from_attribute(t_die, 'DW_AT_type')
                        else: break

                    if t_die and t_die.tag in ('DW_TAG_structure_type', 'DW_TAG_class_type', 'DW_TAG_union_type'):
                        if 'DW_AT_declaration' in t_die.attributes and t_die.attributes['DW_AT_declaration'].value:
                            if 'DW_AT_name' in t_die.attributes:
                                target = t_die.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                                if target in self.structures: self.structures[td_name] = self.structures[target]
                            continue
                        fields = []
                        for child in t_die.iter_children():
                            if child.tag in ('DW_TAG_member', 'DW_TAG_field'):
                                f_name = child.attributes['DW_AT_name'].value.decode('utf-8', errors='replace') if 'DW_AT_name' in child.attributes else "<anonymous>"
                                f_type = "unknown"
                                tt_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                if tt_die: f_type = self._get_type_name(tt_die)
                                fields.append({'name': f_name, 'type': f_type})
                            elif child.tag == 'DW_TAG_inheritance':
                                tt_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                if tt_die: fields.append({'name': '<base>', 'type': self._get_type_name(tt_die)})
                        if td_name not in self.structures or fields: self.structures[td_name] = fields
                except Exception:
                    pass
        except: pass

        del typedefs
        gc.collect()
        return self.structures

    def extract_dwarf_variables(self) -> Dict[str, str]:
        if self.global_vars_dwarf: return self.global_vars_dwarf
        if RUST_PARSER_AVAILABLE and self.parser_backend == "rust_elf_parser":
            if self._try_native_extract():
                return self.global_vars_dwarf
        if not self.elf_file or not self.elf_file.has_dwarf_info(): return {}
        logger.info("Extracting variables from DWARF info...")
        try:
            dwarfinfo = self.elf_file.get_dwarf_info()
            for CU in dwarfinfo.iter_CUs():
                top = CU.get_top_DIE()
                for child in top.iter_children():
                    if child.tag == 'DW_TAG_variable' and 'DW_AT_name' in child.attributes:
                        try:
                            name = child.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                            v_type = "unknown"
                            t_die = self._get_die_from_attribute(child, 'DW_AT_type')
                            if t_die: v_type = self._get_type_name(t_die)
                            self.global_vars_dwarf[name] = v_type
                        except: continue
        except: pass
        return self.global_vars_dwarf

    def search_function(self, name:str, exact: bool = False) -> List[Function]:
        if not self.functions: self.extract_functions()
        name = name.strip()
        filtered = [f for f in self.functions if "_EXIT_" not in f.name and not f.name.endswith("_function_end")]
        if exact: return [f for f in filtered if f.name == name]
        results = [f for f in filtered if name.lower() in f.name.lower()]
        results.sort(key=lambda f: f.name != name)
        return results

    def get_symbol_by_address(self, address: int) -> Optional[Symbol]:
        if not self.symbols: self.extract_symbols()
        for sym in self.symbols:
            if sym.address == address: return sym
        return None

    def get_function_containing_address(self, address: int) -> Optional[Function]:
        if not self._sorted_func_addrs:
            if self._db and self._active_elf_hash:
                self._rebuild_function_address_map_from_db()
            else:
                self._build_function_address_map()
        norm_addr = self._normalize_address(address)
        idx = bisect.bisect_right(self._sorted_func_addrs, norm_addr)
        if idx == 0: return None
        candidate = self._func_addr_map[self._sorted_func_addrs[idx - 1]]
        if candidate.size > 0 and candidate.address <= norm_addr < (candidate.address + candidate.size):
            return candidate
        return None

    def _get_capstone_instance(self, address: int = 0):
        if not CAPSTONE_AVAILABLE or not self.elf_file: return None
        arch = self.elf_file.get_machine_arch()
        try:
            if arch == 'ARM': return capstone.Cs(CS_ARCH_ARM, CS_MODE_THUMB if address & 1 else CS_MODE_ARM)
            elif arch == 'AArch64': return capstone.Cs(CS_ARCH_ARM64, CS_MODE_ARM)
            elif arch in ['x86', 'Intel 80386']: return capstone.Cs(CS_ARCH_X86, CS_MODE_32)
            elif arch in ['x64', 'AMD64', 'x86-64']: return capstone.Cs(CS_ARCH_X86, CS_MODE_64)
            elif arch == 'MIPS': return capstone.Cs(CS_ARCH_MIPS, CS_MODE_MIPS32)
            elif 'TriCore' in arch: return capstone.Cs(CS_ARCH_TRICORE, CS_MODE_TRICORE_162)
        except: return None
        return None

    def get_function_bytes(self, func: Function) -> bytes:
        if not self.elf_file and not self._ensure_elf_file_open(): return b""
        if not self.elf_file: return b""
        for section in self.elf_file.iter_sections():
            if section['sh_flags'] & 0x4:
                start = section['sh_addr']
                size = section['sh_size']
                func_addr = self._normalize_address(func.address)
                if start <= func_addr < start + size:
                    offset = func_addr - start
                    read_size = size - offset if offset + func.size > size else func.size
                    return section.data()[offset : offset + read_size]
        return b""

    def extract_subcalls(self, func_name: str) -> List[str]:
        if not CAPSTONE_AVAILABLE: return ["Capstone not installed"]
        if not self._sorted_func_addrs:
            if self._db and self._active_elf_hash:
                self._rebuild_function_address_map_from_db()
            else:
                self._build_function_address_map()
        if self._db and self._active_elf_hash:
            matches = self.search_function(func_name, exact=True)
            func = matches[0] if matches else None
        else:
            func = next((f for f in self.functions if f.name == func_name), None)
        if not func: return ["Function not found"]
        
        # If size is 0, try to estimate it from next function
        if func.size == 0:
            start_addr = self._normalize_address(func.address)
            idx = bisect.bisect_right(self._sorted_func_addrs, start_addr)
            if idx < len(self._sorted_func_addrs):
                next_addr = self._sorted_func_addrs[idx]
                func.size = next_addr - start_addr
            else:
                func.size = 0x200 # Fallback default size
        
        code = self.get_function_bytes(func)
        if not code: return ["Could not retrieve function code"]

        md = self._get_capstone_instance(func.address)
        if not md: return ["Capstone init failed"]
        
        # Enable skipdata to skip unknown instructions
        md.skipdata = True
        # Detail mode is required to inspect insn.operands below.
        md.detail = True

        calls = set()
        start_addr = self._normalize_address(func.address)
        
        instruction_count = 0
        try:
            # Use disasm generator to avoid loading all instructions into memory
            for insn in md.disasm(code, start_addr):
                instruction_count += 1
                # Added CALLA, FCALL for TriCore
                if insn.mnemonic.upper() in ['CALL', 'BL', 'BLX', 'JAL', 'JALR', 'JL', 'CALLA', 'FCALL']:
                    if len(insn.operands) > 0:
                        op = insn.operands[0]
                        if op.type == 2: # IMM
                            # Fix: Mask address to 32-bit to avoid signed/unsigned mismatch issues
                            target = op.imm & 0xFFFFFFFF
                            norm_target = self._normalize_address(target)
                            
                            # Priority 1: Exact Function Match from Map
                            if norm_target in self._func_addr_map:
                                calls.add(self._func_addr_map[norm_target].name)
                            else:
                                # Priority 2: Containing Function
                                cont_func = self.get_function_containing_address(target)
                                if cont_func: calls.add(cont_func.name)
                                else:
                                    # Priority 3: Symbol Table
                                    sym = self.get_symbol_by_address(target)
                                    if sym: calls.add(sym.name)
                                    else: calls.add(f"0x{target:x}")
        except Exception as e:
            return [f"Disassembly error: {e}"]
            
        if instruction_count == 0:
            return ["No instructions disassembled (check architecture/mode)"]

        return sorted(list(calls))

    # ------------------------------------------------------------------
    # DB-backed interface
    # ------------------------------------------------------------------

    def extract_all_streaming_to_db(self, db) -> None:
        """
        Parse the ELF and write each category directly to DB in batches
        without ever accumulating all lists in RAM simultaneously.
        Peak RAM is ~one category at a time instead of the entire ELF.
        """
        if not self.md5_hash:
            return

        if db.has_elf(self.md5_hash):
            self._db = db
            self._active_elf_hash = self.md5_hash
            self.close()
            return

        # Scrub any partial/interrupted records from a prior failed run
        db.delete_elf(self.md5_hash)

        if RUST_PARSER_AVAILABLE and self.parser_backend == "rust_elf_parser":
            try:
                # Phase logging: the native path does its heavy work inside one
                # parse_elf() call + a big json.loads(), which used to leave the
                # loading window silent (and json.loads briefly holds the GIL).
                # These lines tell the user the app is working through each phase.
                logger.info("Parsing ELF with the native Rust parser…")
                json_str = rust_elf_parser.parse_elf(str(self.elf_path))
                logger.info("Decoding parsed ELF data…")
                data = json.loads(json_str)
                self.symbol_prefix_stripped = normalize_native_output(data)

                if not self._native_result_is_sane(data):
                    # KI-01: corrupted-but-parseable output (a stale pre-fix
                    # native module, or a relocation regression) must never be
                    # bulk-inserted into the project DB. This is the app's
                    # production import path — the in-memory gate in
                    # _try_native_extract does not cover it.
                    logger.warning(
                        "Native parser output for %s failed the sanity check "
                        "(KI-01 ET_REL corruption signature) — discarding it "
                        "and falling back to the pyelftools streaming path.",
                        self.elf_path)
                    self._fallback_to_pyelftools()
                else:
                    n_sym = len(data.get("symbols", []))
                    n_fn = len(data.get("functions", []))
                    logger.info(f"Writing {n_sym} symbols and {n_fn} functions to the database…")
                    db.bulk_insert_symbols(self.md5_hash, data.get("symbols", []))
                    db.bulk_insert_functions(self.md5_hash, data.get("functions", []))
                    logger.info("Writing structures and global variables…")
                    db.bulk_insert_structures(self.md5_hash, data.get("structures", {}))
                    db.bulk_insert_global_vars(self.md5_hash, data.get("global_vars", {}))
                    # #6D: inlined-subroutine records — functions that run but
                    # may have no symbol (optimizer pasted them into callers).
                    db.bulk_insert_inlined_functions(
                        self.md5_hash, data.get("inlined_functions", []))

                    db.register_elf(self.md5_hash, str(self.elf_path) if self.elf_path else "", "rust_elf_parser")

                    self._db = db
                    self._active_elf_hash = self.md5_hash
                    db.commit()
                    logger.info("ELF extraction complete (native Rust parser).")
                    self.close()
                    return
            except Exception as e:
                logger.warning(f"Native streaming extraction failed: {e}. Falling back to Python streaming.")
                self.parser_backend = "pyelftools"
                if not self.elf_file:
                    try:
                        with open(self.elf_path, 'rb') as f:
                            raw_data = f.read()
                        self.stream = io.BytesIO(raw_data)
                        self._load_elf_file()
                    except Exception as e2:
                        logger.error(f"Failed to open ELF file for fallback parser: {e2}")

        # -- Phase 1: symbols (streamed in batches) --------------------------
        BATCH = 2000
        sym_batch = []
        func_symbols = []   # only the STT_FUNC subset kept for phase 2
        for sym in self._generate_symbols():
            sym_batch.append(sym)
            if sym.symbol_type == 'STT_FUNC' and keep_function_name(sym.name):
                func_symbols.append(sym)
            if len(sym_batch) >= BATCH:
                db.bulk_insert_symbols(self.md5_hash, sym_batch)
                sym_batch = []
        if sym_batch:
            db.bulk_insert_symbols(self.md5_hash, sym_batch)
        del sym_batch

        # -- Phase 2: functions (built from the small func_symbols list) ------
        functions = [
            Function(name=s.name, address=s.address, size=s.size, parameters=[])
            for s in func_symbols
        ]
        del func_symbols

        # -- Phases 3-5: single DWARF pass (Fix A) ----------------------------
        # Replaces three separate iter_CUs() calls with one, cutting peak DWARF
        # memory from ~3× per-CU cost to ~1× per-CU cost.  Structures and
        # global vars are flushed to DB after each CU so only one CU's worth
        # of data is held in Python at a time.  Typedef DIEs are replaced with
        # plain scalar dicts (Fix B) to break the DIE→CU→buffer reference chain.
        logger.info(f"Found {len(functions)} functions; extracting DWARF debug info "
                    "(parameters, structures, globals)…")
        self.functions = functions
        self._extract_dwarf_single_pass(db)
        self.functions = []
        del functions
        self.structures = {}
        self.global_vars_dwarf = {}

        db.register_elf(self.md5_hash, str(self.elf_path) if self.elf_path else "", "pyelftools")

        # Wire up DB-backed mode
        self._db = db
        self._active_elf_hash = self.md5_hash
        db.commit()
        self.close()
        gc.collect()

    # ------------------------------------------------------------------
    # Single-pass DWARF extraction (Fix A + Fix B)
    # ------------------------------------------------------------------

    def _extract_dwarf_single_pass(self, db) -> None:
        """
        Iterate all DWARF CUs exactly once to enrich functions with parameters,
        extract structures, and collect global variables simultaneously.

        Fix A: replaces the three separate iter_CUs() calls in
        extract_function_parameters / extract_structures / extract_dwarf_variables
        with a single pass, cutting peak DWARF RAM from ~3× per-CU cost to
        ~1× per-CU cost.  Structures and global vars are flushed to DB after
        each CU so only one CU's worth of Python data is live at a time.

        Fix B: typedef DIEs are stored as plain scalar dicts (name + absolute
        type_offset) instead of live DIE objects.  This breaks the reference
        chain typedef-list → DIE → CU → raw byte buffer so Python's reference
        counter can reclaim CU objects as iteration moves forward, even though
        pyelftools' internal _CU_cache keeps its own copy.
        """
        if not self.elf_file or not self.elf_file.has_dwarf_info():
            db.bulk_insert_functions(self.md5_hash, self.functions)
            return

        dwarfinfo = self.elf_file.get_dwarf_info()
        func_map = {f.name: f for f in self.functions}

        # Typedefs: plain scalars only — no DIE/CU references held across CUs.
        all_typedefs: list = []  # [{'name': str, 'type_offset': int}, ...]

        _STRUCT_TAGS = ('DW_TAG_structure_type', 'DW_TAG_class_type', 'DW_TAG_union_type')
        _REL_REF_FORMS = frozenset((
            'DW_FORM_ref1', 'DW_FORM_ref2', 'DW_FORM_ref4',
            'DW_FORM_ref8', 'DW_FORM_ref_udata',
        ))

        for CU in dwarfinfo.iter_CUs():
            cu_structures: dict = {}
            cu_vars: dict = {}

            # Track depth so we can recognise file-scope (depth-1) variables.
            # Null DIEs (tag=None) in the DWARF byte stream signal the end of
            # a sibling list and decrement depth; a DIE with has_children=True
            # increments it for the next round of siblings.
            depth = 0

            for DIE in CU.iter_DIEs():
                if DIE.tag is None:      # DWARF null terminator — close scope
                    depth -= 1
                    continue

                current_depth = depth
                if DIE.has_children:
                    depth += 1

                tag = DIE.tag

                # --- function parameter enrichment ---
                if tag == 'DW_TAG_subprogram':
                    if 'DW_AT_name' not in DIE.attributes:
                        continue
                    try:
                        func_name = DIE.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                        if func_name in func_map:
                            params = []
                            for child in DIE.iter_children():
                                if (child.tag == 'DW_TAG_formal_parameter'
                                        and 'DW_AT_name' in child.attributes):
                                    p_name = child.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                                    p_type = "unknown"
                                    t_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                    if t_die:
                                        p_type = self._get_type_name(t_die)
                                    params.append({'name': p_name, 'type': p_type})
                            func_map[func_name].parameters = params
                    except Exception:
                        pass

                # --- structure / class / union extraction ---
                elif tag in _STRUCT_TAGS:
                    if ('DW_AT_declaration' in DIE.attributes
                            and DIE.attributes['DW_AT_declaration'].value):
                        continue
                    s_name = None
                    if 'DW_AT_name' in DIE.attributes:
                        s_name = DIE.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                    elif 'DW_AT_specification' in DIE.attributes:
                        spec = self._get_die_from_attribute(DIE, 'DW_AT_specification')
                        if spec and 'DW_AT_name' in spec.attributes:
                            s_name = spec.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                    if s_name:
                        fields = []
                        for child in DIE.iter_children():
                            if child.tag in ('DW_TAG_member', 'DW_TAG_field'):
                                f_name = (child.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                                          if 'DW_AT_name' in child.attributes else "<anonymous>")
                                f_type = "unknown"
                                t_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                if t_die:
                                    f_type = self._get_type_name(t_die)
                                fields.append({'name': f_name, 'type': f_type})
                            elif child.tag == 'DW_TAG_inheritance':
                                t_die = self._get_die_from_attribute(child, 'DW_AT_type')
                                if t_die:
                                    fields.append({'name': '<base>', 'type': self._get_type_name(t_die)})
                        if fields or s_name not in cu_structures:
                            cu_structures[s_name] = fields

                # --- typedef: store only scalars (Fix B) ---
                elif tag == 'DW_TAG_typedef':
                    if 'DW_AT_name' not in DIE.attributes or 'DW_AT_type' not in DIE.attributes:
                        continue
                    td_name = DIE.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                    attr = DIE.attributes['DW_AT_type']
                    abs_offset = attr.value
                    if hasattr(attr, 'form') and attr.form in _REL_REF_FORMS:
                        abs_offset += CU.cu_offset
                    all_typedefs.append({'name': td_name, 'type_offset': abs_offset})

                # --- file-scope global variable (direct child of compile unit) ---
                elif tag == 'DW_TAG_variable' and current_depth == 1:
                    if 'DW_AT_name' not in DIE.attributes:
                        continue
                    try:
                        name = DIE.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                        v_type = "unknown"
                        t_die = self._get_die_from_attribute(DIE, 'DW_AT_type')
                        if t_die:
                            v_type = self._get_type_name(t_die)
                        cu_vars[name] = v_type
                    except Exception:
                        continue

            # Flush after each CU — only one CU's worth of data in memory
            if cu_structures:
                db.bulk_insert_structures(self.md5_hash, cu_structures)
            if cu_vars:
                db.bulk_insert_global_vars(self.md5_hash, cu_vars)

        # Flush enriched functions once (they were built incrementally via func_map)
        db.bulk_insert_functions(self.md5_hash, self.functions)

        # --- typedef resolution pass ---
        # pyelftools' _CU_cache still holds all CU objects, so get_DIE_from_refaddr
        # works even though we dropped our Python-level references above.
        typedef_structs: dict = {}
        for td in all_typedefs:
            td_name = td['name']
            try:
                t_die = dwarfinfo.get_DIE_from_refaddr(td['type_offset'])
                seen: set = set()
                while t_die and t_die.offset not in seen:
                    seen.add(t_die.offset)
                    if t_die.tag in ('DW_TAG_const_type', 'DW_TAG_volatile_type', 'DW_TAG_typedef'):
                        t_die = self._get_die_from_attribute(t_die, 'DW_AT_type')
                    else:
                        break

                if t_die and t_die.tag in _STRUCT_TAGS:
                    if ('DW_AT_declaration' in t_die.attributes
                            and t_die.attributes['DW_AT_declaration'].value):
                        # Forward declaration: resolve alias via DB lookup
                        if 'DW_AT_name' in t_die.attributes:
                            target = t_die.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                            fields = self._lookup_structure_fields(db, self.md5_hash, target)
                            if fields is not None:
                                typedef_structs[td_name] = fields
                        continue
                    fields = []
                    for child in t_die.iter_children():
                        if child.tag in ('DW_TAG_member', 'DW_TAG_field'):
                            f_name = (child.attributes['DW_AT_name'].value.decode('utf-8', errors='replace')
                                      if 'DW_AT_name' in child.attributes else "<anonymous>")
                            f_type = "unknown"
                            tt_die = self._get_die_from_attribute(child, 'DW_AT_type')
                            if tt_die:
                                f_type = self._get_type_name(tt_die)
                            fields.append({'name': f_name, 'type': f_type})
                        elif child.tag == 'DW_TAG_inheritance':
                            tt_die = self._get_die_from_attribute(child, 'DW_AT_type')
                            if tt_die:
                                fields.append({'name': '<base>', 'type': self._get_type_name(tt_die)})
                    typedef_structs[td_name] = fields
            except Exception:
                pass

        if typedef_structs:
            db.bulk_insert_structures(self.md5_hash, typedef_structs)

        db.commit()

    @staticmethod
    def _lookup_structure_fields(db, elf_hash: str, name: str) -> Optional[list]:
        """Fetch one struct's parsed fields list from elf_structures, or None.

        The raw SELECT bypasses ProjectDatabase's decrypting getters, and
        elf_structures.fields is a category-A encrypted column — so the value
        MUST go through db._dec_text before json.loads, or encrypted projects
        get `fb1:…` ciphertext and the parse fails."""
        row = db.execute(
            "SELECT fields FROM elf_structures"
            " WHERE elf_hash=? AND name=? LIMIT 1",
            (elf_hash, name)
        ).fetchone()
        if not row or not row[0]:
            return None
        try:
            return json.loads(db._dec_text("A", row[0]))
        except (ValueError, TypeError):
            return None

    def flush_to_db(self, db) -> None:
        """
        Bulk-insert all in-memory ELF data into the DB, then clear RAM lists.
        Call after extract_all() to drop the memory spike.
        """
        if not self.md5_hash:
            return
        if db.has_elf(self.md5_hash):
            # Already imported — just wire up the DB reference
            self._db = db
            self._active_elf_hash = self.md5_hash
            self.close()
            return

        # Scrub any partial/interrupted records from a prior failed run
        db.delete_elf(self.md5_hash)

        db.bulk_insert_symbols(self.md5_hash, self.symbols)
        db.bulk_insert_functions(self.md5_hash, self.functions)
        db.bulk_insert_structures(self.md5_hash, self.structures)
        db.bulk_insert_global_vars(self.md5_hash, self.global_vars_dwarf)

        db.register_elf(self.md5_hash, str(self.elf_path) if self.elf_path else "")

        self._db = db
        self._active_elf_hash = self.md5_hash

        # Free parser/pyelftools RAM after the DB owns the data.
        self.close()
        gc.collect()

    def load_from_db(self, db, elf_hash: str) -> None:
        """
        Wire the parser to DB-backed mode for an already-imported ELF.
        Does NOT load any lists into RAM.
        """
        self._db = db
        self._active_elf_hash = elf_hash
        self.md5_hash = elf_hash
        self.symbols = []
        self.functions = []
        self.structures = {}
        self.global_vars_dwarf = {}

    def _rebuild_function_address_map_from_db(self) -> None:
        if not self._db or not self._active_elf_hash:
            return
        rows = self._db.get_functions_for_address_map(self._active_elf_hash)
        self._func_addr_map = {}
        for r in rows:
            name, address, size = r[0], r[1], r[2]
            norm = self._normalize_address(address)
            self._func_addr_map[norm] = Function(name, address, size, [])
        self._sorted_func_addrs = sorted(self._func_addr_map.keys())

    def export_elf_cache(self, cache_dir: str) -> Optional[str]:
        """
        Write an elf_[hash].json cache file to cache_dir.
        Returns the path written, or None on failure.
        The JSON format is identical to save_cache() so load_cache() can read it.
        """
        if not self._db or not self._active_elf_hash:
            return None
        h = self._active_elf_hash
        os.makedirs(cache_dir, exist_ok=True)
        out_path = os.path.join(cache_dir, f"elf_{h}.json")
        # Write to a temp path and rename into place on success: the JSON is
        # written incrementally, so a mid-write failure would otherwise leave a
        # truncated file — and a failure BEFORE the write starts (closed DB,
        # corrupt encrypted row) must not touch a pre-existing good cache.
        tmp_path = out_path + ".tmp"
        try:
            elf_info = self._db.execute(
                "SELECT elf_path FROM elf_index WHERE elf_hash=?", (h,)
            ).fetchone()
            elf_path_str = elf_info[0] if elf_info else ""

            sym_rows = self._db.execute(
                "SELECT name, address, size, sym_type, binding, section"
                " FROM elf_symbols WHERE elf_hash=?", (h,)
            )
            func_rows = self._db.execute(
                "SELECT name, address, size, parameters, return_type"
                " FROM elf_functions WHERE elf_hash=?", (h,)
            )
            structs = self._db.get_all_structures(h)
            gvars = self._db.get_all_global_vars(h)

            with open(tmp_path, "w", encoding="utf-8") as f:
                import json as _json
                f.write("{\n")
                f.write(f'  "elf_path": {_json.dumps(elf_path_str)},\n')
                f.write(f'  "elf_hash": {_json.dumps(h)},\n')

                f.write('  "symbols": [\n')
                first = True
                for s in sym_rows:
                    d = {
                        "name": s[0], "address": s[1], "size": s[2],
                        "symbol_type": s[3], "binding": s[4], "section": s[5]
                    }
                    if not first:
                        f.write(",\n")
                    f.write("    " + _json.dumps(d))
                    first = False
                if not first:
                    f.write("\n")
                f.write("  ],\n")

                f.write('  "functions": [\n')
                first = True
                for fn in func_rows:
                    # parameters/return_type are category-A encrypted columns —
                    # decrypt before parsing/writing (the raw SELECT above
                    # bypasses ProjectDatabase's decrypting getters).
                    dec_params = self._db._dec_text("A", fn[3])
                    d = {
                        "name": fn[0], "address": fn[1], "size": fn[2],
                        "parameters": _json.loads(dec_params) if dec_params else [],
                        "return_type": self._db._dec_text("A", fn[4])
                    }
                    if not first:
                        f.write(",\n")
                    f.write("    " + _json.dumps(d))
                    first = False
                if not first:
                    f.write("\n")
                f.write("  ],\n")

                f.write(f'  "structures": {_json.dumps(structs)},\n')
                f.write(f'  "global_vars": {_json.dumps(gvars)}\n')
                f.write("}")
            os.replace(tmp_path, out_path)
            return out_path
        except Exception as e:
            logger.warning(f"Failed to export ELF cache: {e}")
            # Only the temp file can be dirty; out_path still holds whatever
            # was there before (a prior good export, or nothing).
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            return None

    @staticmethod
    def import_elf_cache_to_db(json_path: str, db) -> Optional[str]:
        """
        Import a JSON cache file directly into the DB without building in-memory lists.
        Returns the elf_hash on success, None on failure.
        """
        import json as _json
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = _json.load(f)
            if "database" in data:
                data = data["database"]

            elf_hash = data.get("elf_hash")
            elf_path = data.get("elf_path", "")
            if not elf_hash:
                return None

            if db.has_elf(elf_hash):
                return elf_hash

            db.register_elf(elf_hash, elf_path)
            db.bulk_insert_symbols(elf_hash, data.get("symbols", []))
            db.bulk_insert_functions(elf_hash, data.get("functions", []))
            db.bulk_insert_structures(elf_hash, data.get("structures", {}))
            db.bulk_insert_global_vars(elf_hash, data.get("global_vars", {}))
            return elf_hash
        except Exception as e:
            logger.warning(f"Failed to import ELF cache to DB: {e}")
            return None

    # ------------------------------------------------------------------
    # Overridden query methods — DB-backed when available
    # ------------------------------------------------------------------

    def search_function(self, name: str, exact: bool = False) -> List[Function]:
        if self._db and self._active_elf_hash:
            rows = self._db.search_functions(self._active_elf_hash, name, exact)
            return [Function(r["name"], r["address"], r["size"],
                             r["parameters"], r["return_type"]) for r in rows]
        # Fallback to in-memory
        if not self.functions:
            self.extract_functions()
        name = name.strip()
        filtered = [f for f in self.functions
                    if "_EXIT_" not in f.name and not f.name.endswith("_function_end")]
        if exact:
            return [f for f in filtered if f.name == name]
        results = [f for f in filtered if name.lower() in f.name.lower()]
        results.sort(key=lambda f: f.name != name)
        return results

    def get_symbol_by_address(self, address: int) -> Optional[Symbol]:
        if self._db and self._active_elf_hash:
            row = self._db.get_symbol_by_address(self._active_elf_hash, address)
            if row:
                return Symbol(row[0], row[1], row[2], row[3], row[4], row[5])
            return None
        # Fallback
        if not self.symbols:
            self.extract_symbols()
        for sym in self.symbols:
            if sym.address == address:
                return sym
        return None

    def get_statistics(self) -> Dict[str, Union[int, str]]:
        if self._db and self._active_elf_hash:
            return self._db.get_elf_stats(self._active_elf_hash)
        if not self.symbols:
            self.extract_symbols()
        return {
            'total_symbols': len(self.symbols),
            'functions': len([s for s in self.symbols if s.symbol_type == 'STT_FUNC']),
            'objects': len([s for s in self.symbols if s.symbol_type == 'STT_OBJECT']),
            'parser_backend': self.parser_backend
        }

def main():
    project_root = Path(os.getcwd())
    resources_dir = project_root / "Resources"
    resources_dir.mkdir(exist_ok=True)

    print("\n" + "="*60)
    print("ELF PARSER - MAIN MENU")
    print("="*60)
    print("1. Load New ELF File")
    print("2. Load JSON Database")
    print("q. Quit")
    
    choice = input("\n> ").strip().lower()
    if choice == 'q': return

    parser = ELFParser()
    
    if choice == '1':
        print("Enter the path to the .elf file: ")
        elf_path = input().strip()
        cache_file = resources_dir / (Path(elf_path).name + ".json")
        
        try:
            parser.load_elf(elf_path)
            
            loaded_from_cache = False
            if cache_file.exists():
                # Check cache
                with open(cache_file, 'r') as f:
                    data = json.load(f)
                
                if data.get("elf_hash") == parser.md5_hash:
                    print(f"\nCache found for {Path(elf_path).name} and matches ELF.")
                    print("Load from cache? (Y/n)")
                    if input("> ").strip().lower() != 'n':
                        if parser.load_cache(str(cache_file)):
                            loaded_from_cache = True
                else:
                    print("\nCache found but MD5 mismatch. Re-parsing ELF...")
            
            if not loaded_from_cache:
                print("Parsing ELF file (this may take a moment)...")
                parser.extract_all()
                print("Saving to cache...")
                parser.save_cache(str(cache_file))
                
        except Exception as e:
            logger.error(f"Error loading ELF: {e}")
            return

    elif choice == '2':
        json_files = list(resources_dir.glob("*.json"))
        if not json_files:
            print("No JSON databases found in Resources folder.")
            return
            
        print("\nAvailable Databases:")
        for i, f in enumerate(json_files, 1):
            print(f"{i}. {f.name}")
            
        print("\nSelect database to load:")
        try:
            idx = int(input("> ").strip())
            if 1 <= idx <= len(json_files):
                target_json = json_files[idx-1]
                print(f"Loading {target_json.name}...")
                if not parser.load_cache(str(target_json)):
                    print("Failed to load cache.")
                    return
            else:
                print("Invalid selection.")
                return
        except ValueError:
            print("Invalid input.")
            return
    else:
        print("Invalid selection.")
        return

    # Main Interaction Loop
    try:
        # Helper for printing tree
        def print_struct_tree(struct_name, indent="  ", visited=None):
            if visited is None: visited = set()
            if struct_name in visited:
                print(f"{indent}...(recursive {struct_name})")
                return
            visited.add(struct_name)
            
            if struct_name in parser.structures:
                print(f"{indent}Structure: {struct_name}")
                for field in parser.structures[struct_name]:
                    f_name, f_type = field['name'], field['type']
                    base = f_type.replace('*','').replace('const ','').replace('volatile ','').replace('struct ','').strip()
                    if base in parser.structures:
                        print(f"{indent}  - {f_name}: {f_type}")
                        print_struct_tree(base, indent + "    ", visited.copy())
                    else:
                        print(f"{indent}  - {f_name}: {f_type}")

        while True:
            print("\n" + "=" * 60)
            print("Select Search Mode:")
            print("1. Search Functions (shows subcalls)")
            print("2. Search Parameters/Structures (shows content)")
            print("q. Quit")
            print("="*60)
            
            mode = input("\n> ").strip().lower()
            if mode == 'q': break
            
            if mode == '1':
                print("Enter function name to search:")
                usr_fct = input("> ").strip()
                if not usr_fct: continue
                
                results = parser.search_function(usr_fct)
                if not results:
                    print("No functions found.")
                    continue
                    
                for idx, result in enumerate(results, 1):
                    print(f"\n{idx}: {result.name} (Addr: 0x{result.address:08x})")
                    
                print ("\nEnter index to show details (or 0 to skip): ")
                try:
                    idx = int(input("> ").strip())
                    if 1 <= idx <= len(results):
                        func = results[idx - 1]
                        print(f"\nFunction: {func.name}")
                        print(f"  Address: 0x{func.address:08x}")
                        print(f"  Parameters:")
                        for param in func.parameters:
                            print(f"    - {param['name']} ({param['type']})")
                        
                        print(f"  Subfunctions called:")
                        subcalls = parser.extract_subcalls(func.name)
                        if not subcalls: print("    (None)")
                        for call in subcalls: print(f"    - {call}")
                except ValueError: pass

            elif mode == '2':
                print("Enter parameter/structure/variable name to search:")
                usr_var = input("> ").strip()
                if not usr_var: continue
                
                # Collect matches
                matches = []
                # Structs
                for s in parser.structures:
                    if usr_var.lower() in s.lower():
                        matches.append(('Struct', s))
                # Vars
                for v, t in parser.global_vars_dwarf.items():
                    if usr_var.lower() in v.lower():
                        matches.append(('Variable', v, t))
                
                if not matches:
                    print("No matches found.")
                    continue
                    
                print(f"\nFound {len(matches)} matches:")
                for i, m in enumerate(matches, 1):
                    if m[0] == 'Struct':
                        print(f"{i}. [Struct] {m[1]}")
                    else:
                        print(f"{i}. [Variable] {m[1]} (Type: {m[2]})")
                        
                print("\nSelect index to explore (or 0 to cancel):")
                try:
                    sel = int(input("> ").strip())
                    if 1 <= sel <= len(matches):
                        selection = matches[sel-1]
                        print("\n" + "-"*40)
                        if selection[0] == 'Struct':
                            print_struct_tree(selection[1])
                        else:
                            v_name, v_type = selection[1], selection[2]
                            print(f"Variable: {v_name}")
                            print(f"Type: {v_type}")
                            base = v_type.replace('*','').replace('const ','').replace('volatile ','').replace('struct ','').strip()
                            if base in parser.structures:
                                print_struct_tree(base, indent="  ")
                except ValueError: pass

    except Exception as e:
        logger.error(f"Error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()