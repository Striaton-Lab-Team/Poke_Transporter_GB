"""Runs PTGB's GB payloads on Game Boy ROMs in PyBoy.

For each ROM: the universal payload, the checksum lookup, the specific payload
and the first packet exchange. Then a few ROMs with an unknown global checksum,
which PTGB must turn away before the save is touched.

ROMs are the files and folders given as arguments, or else the entries of
PTGB_ROM_PATH plus the .gb/.gbc files in the repository root. Build the payloads
in tools/gb-payload-generator first.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import io
import os
import re
import sys
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pyboy import PyBoy

REPO_ROOT = Path(__file__).resolve().parents[2]
ROM_PATH_ENV = "PTGB_ROM_PATH"
ROM_SUFFIXES = (".gb", ".gbc")
GEN1_UNIVERSAL = (
    REPO_ROOT
    / "tools/gb-payload-generator/build/universalPayloadGen1/universalPayloadGen1.bin"
)
GEN2_UNIVERSAL = (
    REPO_ROOT
    / "tools/gb-payload-generator/build/universalPayloadGen2/universalPayloadGen2.bin"
)
INCSYM_DIR = REPO_ROOT / "tools/gb-payload-generator/include/incsym"
LINK_HANDLER_H = REPO_ROOT / "include/link_handler.h"
CONTAINER_DEF = REPO_ROOT / "container/GB_Payloads.containerdef"
REQUIREMENTS = Path(__file__).resolve().parent / "requirements.txt"
PCCS_ROM_VALUES_DIR = REPO_ROOT / "PCCS/tools/table-generator/src/gb_rom_values"

# Stack pointer at the enemy party list. Measure it after walking into the Trade Center from a save:
# jumping to the map from another state gives a different depth.
GEN1_PARTY_LIST_SP = 0xDFE5
# loadCurrGameFromChecksum looks Gen 2 checksums up from this row on, Gen 1 ones before it.
GEN2_FIRST_ROM = "GOLD_JP_v0"

# Language suffix of a GameBoyROM variant -> language prefix of its PCCS GB_ROM entry.
PCCS_LANGUAGE = {"EN": "ENG", "FR": "FRE", "DE": "GER", "IT": "ITA", "SP": "SPA"}
EUROPEAN_LANGUAGES = ("FR", "DE", "IT", "SP")
# Gen 1 names are 5 (Japanese) or 10 characters plus the terminator.
JAPANESE_NAME_LENGTH = 6
INTERNATIONAL_NAME_LENGTH = 11
WRAM_START = 0xC000
WRAM_END = 0xE000
ECHO_RAM_START = 0xE000
ECHO_RAM_END = 0xFE00
SRAM_START = 0xA000
SRAM_END = 0xC000
SERIAL_DATA = 0xFF01
SERIAL_CONTROL = 0xFF02
SERIAL_START = 0x80
INTERRUPT_FLAG = 0xFF0F
SERIAL_INTERRUPT = 0x08
ROM_BANK_SIZE = 0x4000
INCSYM_DEF = re.compile(r"\s*DEF\s+(\w+)\s*(?:=|EQU)\s*(?:\$|0[xX])?([0-9a-fA-F]+)")

GB_FRAMES_PER_SECOND = 59.7275
LINK_NORMAL = "normal"
# A copy of the ROM with a global checksum PTGB doesn't know, like a new release would have.
LINK_UNTESTED = "untested"
# Extra runs after the normal ones.
UNTESTED_VARIANTS = ("RED_EN", "YELLOW_EN", "GOLD_EN", "CRYSTAL_EN_v1")
UNTESTED_LABEL = "with an unknown global checksum"
# Cartridge RAM banks by header byte 0x0149.
SRAM_BANKS = {0x00: 0, 0x01: 1, 0x02: 1, 0x03: 4, 0x04: 16, 0x05: 8}

GEN1_META = {
    "RED_JP_v0": ("pokered_jp", JAPANESE_NAME_LENGTH),
    "RED_JP_v1": ("pokered11_jp", JAPANESE_NAME_LENGTH),
    "GREEN_JP_v0": ("pokegreen_jp", JAPANESE_NAME_LENGTH),
    "GREEN_JP_v1": ("pokegreen11_jp", JAPANESE_NAME_LENGTH),
    "BLUE_JP": ("pokeblue_jp", JAPANESE_NAME_LENGTH),
    "YELLOW_JP_v0": ("pokeyellow_jp", JAPANESE_NAME_LENGTH),
    "YELLOW_JP_v1": ("pokeyellow11_jp", JAPANESE_NAME_LENGTH),
    "YELLOW_JP_v2": ("pokeyellow12_jp", JAPANESE_NAME_LENGTH),
    "YELLOW_JP_v3": ("pokeyellow13_jp", JAPANESE_NAME_LENGTH),
    "RED_EN": ("pokered_en", INTERNATIONAL_NAME_LENGTH),
    "BLUE_EN": ("pokeblue_en", INTERNATIONAL_NAME_LENGTH),
    "YELLOW_EN": ("pokeyellow_en", INTERNATIONAL_NAME_LENGTH),
    **{
        f"{game}_{language}": (
            f"poke{game.lower()}_{language.lower()}",
            INTERNATIONAL_NAME_LENGTH,
        )
        for game in ("RED", "BLUE", "YELLOW")
        for language in EUROPEAN_LANGUAGES
    },
}

GEN1_WRAM_SYMBOLS = (
    "wLinkEnemyTrainerName",
    "wSerialEnemyDataBlock",
    "wEnemyPartyCount",
    "wEnemyPartySpecies",
    "wTrainerHeaderPtr",
    "wLinkState",
    "wSerialOtherGameboyRandomNumberListBlock",
)
GEN1_LINK_SYMBOLS = GEN1_WRAM_SYMBOLS + (
    "TradeCenter_PrintPartyListNames",
    "Serial_ExchangeBytes",
    "sMainDataCheckSum",
    "hLoadedROMBank",
)
# Called by the specific payload's first command, ReloadCurrentBox, when the game has them.
GEN1_SPECIFIC_CALLS = ("CallFunctionInTable", "Bankswitch", "SetMapTextPointer")
# The specific payload's text box ends with a jump to PlaceStringAndDelay3, found in bank 1 from these symbols.
GEN1_PLACE_STRING_AND_DELAY3_SYMBOLS = ("PlaceString", "Delay3")
# Yellow builds whose party list printing waits for A presses.
GEN1_PRESS_A_VARIANTS = ("YELLOW_EN",)
# Called by the specific payload's first command, ReplaceTextBox.
GEN2_SPECIFIC_CALLS = ("Predef", "PlaceString", "DelayFrames")

GEN2_META = {
    # Japanese v0 and v1 share their WRAM layout.
    "GOLD_JP_v0": {
        "stem": "pokegold_jp",
        "serial_offset": 0x66,
        "patch_addr": 0xC5D0,
        "stack": 0xDFCB,
    },
    "GOLD_JP_v1": {
        "stem": "pokegold11_jp",
        "serial_offset": 0x66,
        "patch_addr": 0xC5D0,
        "stack": 0xDFCB,
    },
    "SILVER_JP_v0": {
        "stem": "pokesilver_jp",
        "serial_offset": 0x66,
        "patch_addr": 0xC5D0,
        "stack": 0xDFCB,
    },
    "SILVER_JP_v1": {
        "stem": "pokesilver11_jp",
        "serial_offset": 0x66,
        "patch_addr": 0xC5D0,
        "stack": 0xDFCB,
    },
    "CRYSTAL_JP": {
        "stem": "pokecrystal_jp",
        "serial_offset": 0x70,
        "patch_addr": 0xC6D0,
        "stack": 0xC0BB,
    },
    # Entries with a "pccs" (language, game) key take the serial hook, patch
    # list and stack from that PCCS GB_ROM entry. The Japanese games above are
    # hand-typed, as their PCCS entries carry no link fields.
    "GOLD_EN": {"stem": "pokegold_en", "pccs": ("EN", "GOLD")},
    "SILVER_EN": {"stem": "pokesilver_en", "pccs": ("EN", "SILVER")},
    "CRYSTAL_EN_v0": {"stem": "pokecrystal_en", "pccs": ("EN", "CRYSTAL")},
    "CRYSTAL_EN_v1": {"stem": "pokecrystal11_en", "pccs": ("EN", "CRYSTAL")},
    "CRYSTAL_EN_vA": {"stem": "pokecrystalAU_en", "pccs": ("EN", "CRYSTAL")},
    **{
        f"{game}_{language}": {
            "stem": f"poke{game.lower()}_{language.lower()}",
            "pccs": (language, game),
        }
        for game in ("GOLD", "SILVER", "CRYSTAL")
        for language in EUROPEAN_LANGUAGES
    },
}


@dataclass
class Result:
    rom: str
    header: str
    expected: str
    detected: str = "-"
    exploit_reached: bool = False
    checksum_seconds: float | None = None
    checksum_ok: bool = False
    specific_ok: bool = False
    passed: bool = False
    diagnostics: list[str] = field(default_factory=list)

    def add_diag(self, message: str) -> None:
        self.diagnostics.append(message)


@functools.cache
def load_incsym(stem: str) -> dict[str, int]:
    path = INCSYM_DIR / f"{stem}.inc"
    symbols: dict[str, int] = {}
    with path.open(errors="ignore") as handle:
        for line in handle:
            match = INCSYM_DEF.match(line)
            if match:
                symbols.setdefault(match.group(1), int(match.group(2), 16))
    return symbols


def array_block(text: str, name: str, path: Path) -> str:
    match = re.search(rf"\b{name}\[\][^{{]*\{{(.*?)\}};", text, re.DOTALL)
    if match is None:
        raise ValueError(f"no {name} array found in {path}")
    return match.group(1)


def load_link_tables() -> tuple[list[tuple[int, int, int, str]], dict[str, str]]:
    text = LINK_HANDLER_H.read_text()
    rows: list[tuple[int, int, int, str]] = []
    for match in re.finditer(
        r"\{\s*0x([0-9A-Fa-f]{2})\s*,\s*0x([0-9A-Fa-f]{2})\s*,\s*"
        r"0x([0-9A-Fa-f]{2})\s*,\s*(\w+)\s*\}",
        array_block(text, "GameBoyROMChecksumTable", LINK_HANDLER_H),
    ):
        rows.append(
            (
                int(match.group(1), 16),
                int(match.group(2), 16),
                int(match.group(3), 16),
                match.group(4),
            )
        )

    # PTGB indexes GameBoyROMPayloads by the GameBoyROM enum, whose games end at NO_GB_ROM.
    enum = re.search(r"\benum\s+GameBoyROM\s*\{(.*?)\};", text, re.DOTALL)
    if enum is None:
        raise ValueError(f"no GameBoyROM enum found in {LINK_HANDLER_H}")
    members = re.findall(r"(\w+)\s*,", enum.group(1))
    if "NO_GB_ROM" not in members:
        raise ValueError(f"no NO_GB_ROM in the GameBoyROM enum in {LINK_HANDLER_H}")
    variants = members[: members.index("NO_GB_ROM")]
    payloads = re.findall(
        r"GB_PayloadsFiles::(\w+)",
        array_block(text, "GameBoyROMPayloads", LINK_HANDLER_H),
    )
    if len(payloads) != len(variants):
        raise ValueError(
            f"GameBoyROMPayloads has {len(payloads)} entries for "
            f"{len(variants)} GameBoyROM values in {LINK_HANDLER_H}"
        )
    return rows, dict(zip(variants, payloads))


def load_payload_paths() -> dict[str, Path]:
    # Entry names as tools/make-file-container writes them into GB_PayloadsFiles.
    paths: dict[str, Path] = {}
    for line in CONTAINER_DEF.read_text().splitlines():
        if not line or line.startswith(("#", "@")):
            continue
        path, _, alt_name = line.partition(":")
        name = alt_name[:15] or Path(path).name.rsplit(".", 1)[0]
        paths[re.sub(r"[ \t.-]", "_", name).upper()] = REPO_ROOT / path
    return paths


def load_pccs_rom_values() -> dict[str, dict[str, int]]:
    """Parse the PCCS GB_ROM tables into {"FRE_RED": {field: value}} for numeric fields."""
    tables: dict[str, dict[str, int]] = {}
    for path in sorted(PCCS_ROM_VALUES_DIR.glob("gb_rom_values_*.cpp")):
        for match in re.finditer(r"\{\s*//\s*(\w+)([^{}]*)\}", path.read_text()):
            fields = {
                name: int(value, 0)
                for name, value in re.findall(
                    r"\.(\w+)\s*=\s*(0[xX][0-9A-Fa-f]+|\d+)", match.group(2)
                )
            }
            if fields:
                tables[match.group(1)] = fields
    return tables


def pccs_entry(
    pccs: dict[str, dict[str, int]], language: str, game: str
) -> dict[str, int]:
    key = f"{PCCS_LANGUAGE[language]}_{game}"
    if key not in pccs:
        raise ValueError(f"no PCCS GB_ROM entry {key} in {PCCS_ROM_VALUES_DIR}")
    return pccs[key]


def is_wram(address: int) -> bool:
    return WRAM_START <= address < WRAM_END


def wram_address(address: int) -> int:
    """Map a 16-bit or banked WRAM address, including its echo RAM mirror, to WRAM."""
    address &= 0xFFFF
    if ECHO_RAM_START <= address < ECHO_RAM_END:
        address -= ECHO_RAM_START - WRAM_START
    return address


def translate_wram(
    name: str, reference: dict[str, int], known: dict[str, int]
) -> int:
    # Shift an English WRAM symbol by the offset of the known symbols around it.
    # Both sides have to agree, otherwise the layout changed in between.
    target = reference[name]
    anchors = sorted(
        (reference[anchor], known[anchor] - reference[anchor])
        for anchor in known
        if anchor in reference and is_wram(reference[anchor]) and is_wram(known[anchor])
    )
    below = [shift for address, shift in anchors if address <= target]
    above = [shift for address, shift in anchors if address >= target]
    if not below or not above or below[-1] != above[0]:
        raise ValueError(
            f"cannot place {name}: anchor shifts around English {target:#06x} "
            f"are {below[-1:] or 'none'} below and {above[:1] or 'none'} above"
        )
    return target + below[-1]


def find_party_list_names(rom_bytes: bytes, species_addr: int) -> int:
    # TradeCenter_DrawPartyLists calls it for the player's party, then loads HL
    # and DE for the enemy party and falls through into it.
    for address in range(0x4000, 0x8000 - 9):
        entry = address + 9
        if (
            rom_bytes[address : address + 3] == bytes([0xCD, entry & 0xFF, entry >> 8])
            and rom_bytes[address + 3] == 0x21
            and rom_bytes[address + 6 : address + 9]
            == bytes([0x11, species_addr & 0xFF, species_addr >> 8])
        ):
            return entry
    raise ValueError(
        f"no TradeCenter_PrintPartyListNames fall-through for species {species_addr:#06x}"
    )


def find_main_data_checksum(rom_bytes: bytes, bank: int, routine: int) -> int:
    """Read sMainDataCheckSum from the `ld c, a / ld a, [nn] / cp c` check in a save loader."""
    start = bank * ROM_BANK_SIZE + routine - ROM_BANK_SIZE
    match = re.compile(rb"\x4F\xFA(..)\xB9", re.DOTALL).search(
        rom_bytes, start, (bank + 1) * ROM_BANK_SIZE
    )
    if match is None:
        raise ValueError(f"no save checksum comparison after {bank:02X}:{routine:04X}")
    address = int.from_bytes(match.group(1), "little")
    if not SRAM_START <= address < SRAM_END:
        raise ValueError(f"save checksum operand {address:#06x} is not in SRAM")
    return address


def derive_gen1_symbols(
    variant: str,
    symbols: dict[str, int],
    rom_bytes: bytes,
    pccs: dict[str, dict[str, int]],
) -> dict[str, int]:
    # The European symbol files are short. WRAM comes from PCCS or the English
    # symbols, ROM and SRAM addresses are read from the code that uses them.
    game, language = variant.split("_")
    reference = load_incsym(f"poke{game.lower()}_en")
    known = {name: value & 0xFFFF for name, value in pccs_entry(pccs, language, game).items()}
    known.update(symbols)

    derived = dict(known)
    for name in GEN1_WRAM_SYMBOLS:
        if name not in derived:
            derived[name] = translate_wram(name, reference, known)

    bankswitch = known["Bankswitch"]
    if rom_bytes[bankswitch] != 0xF0:
        raise ValueError(
            f"Bankswitch at {bankswitch:#06x} does not start with ldh a, [hLoadedROMBank]"
        )
    derived["hLoadedROMBank"] = 0xFF00 | rom_bytes[bankswitch + 1]
    derived["TradeCenter_PrintPartyListNames"] = find_party_list_names(
        rom_bytes, derived["wEnemyPartySpecies"]
    )
    derived["sMainDataCheckSum"] = find_main_data_checksum(
        rom_bytes, reference["TryLoadSaveFileBank"], known["TryLoadSaveFile"]
    )
    return derived


def gen1_symbols(
    variant: str,
    stem: str,
    rom_bytes: bytes,
    pccs: dict[str, dict[str, int]],
) -> dict[str, int]:
    symbols = load_incsym(stem)
    if all(name in symbols for name in GEN1_LINK_SYMBOLS):
        return symbols
    return derive_gen1_symbols(variant, symbols, rom_bytes, pccs)


def find_partner_name_call(rom_bytes: bytes, place_string: int, tilemap: int) -> tuple[int, int, int]:
    """Find the bank, name and tilemap addresses the trade screen prints the partner's name with.

    It's the second of two `ld hl, nn / ld de, nn / call PlaceString`, right after the player's at the top of the screen.
    """
    def call(side: str) -> bytes:
        return (
            rf"\x21(?P<{side}_hl>..)\x11(?P<{side}_de>.[\xD0-\xDF])\xCD".encode()
            + re.escape(place_string.to_bytes(2, "little"))
        )

    def word(match: re.Match[bytes], name: str) -> int:
        return int.from_bytes(match.group(name), "little")

    # A lookahead, so a call right before the player's doesn't hide it.
    pattern = re.compile(rb"(?=" + call("player") + rb".{0,3}?" + call("partner") + rb")", re.S)
    found = [
        (match.start() // ROM_BANK_SIZE, word(match, "partner_de"), word(match, "partner_hl"))
        for match in pattern.finditer(rom_bytes)
        if tilemap <= word(match, "player_hl") < tilemap + 2 * 20
    ]
    if len(found) != 1:
        raise ValueError(f"found {len(found)} calls printing the trade partner's name, expected 1")
    return found[0]


def find_place_string_and_delay3(rom_bytes: bytes, symbols: dict[str, int]) -> int:
    """Find `call PlaceString / ld a, 1 / ldh [nn], a / jp Delay3` in bank 1."""
    place_string, delay3 = (symbols[name] for name in GEN1_PLACE_STRING_AND_DELAY3_SYMBOLS)
    pattern = re.compile(
        b"\xCD" + re.escape(place_string.to_bytes(2, "little"))
        + b"\x3E\x01\xE0.\xC3" + re.escape(delay3.to_bytes(2, "little")),
        re.S,
    )
    found = [match.start() for match in pattern.finditer(rom_bytes, ROM_BANK_SIZE, 2 * ROM_BANK_SIZE)]
    if len(found) != 1:
        raise ValueError("PlaceStringAndDelay3 is not in bank 1 exactly once")
    return found[0]


def gen1_specific_jumps(symbols: dict[str, int], rom_bytes: bytes) -> dict[str, int]:
    if not all(name in symbols for name in GEN1_PLACE_STRING_AND_DELAY3_SYMBOLS):
        return {}
    return {"PlaceStringAndDelay3": find_place_string_and_delay3(rom_bytes, symbols)}


def header_triple(region_bytes: bytes) -> tuple[int, int, int]:
    return region_bytes[0x014D], region_bytes[0x014E], region_bytes[0x014F]


def find_header_variant(
    rom_bytes: bytes, rows: list[tuple[int, int, int, str]]
) -> tuple[str | None, tuple[int, int, int]]:
    triple = header_triple(rom_bytes)
    for row0, row1, row2, enum_name in rows:
        if (row0, row1, row2) == triple:
            return enum_name, triple
    return None, triple


def lookup_ptgb_checksum(
    byte0: int,
    byte1: int,
    byte2: int,
    rows: list[tuple[int, int, int, str]],
    gen: int,
) -> str | None:
    if ((byte0 + byte1) & 0x7F) != byte2:
        return None
    gen2_start = next(index for index, row in enumerate(rows) if row[3] == GEN2_FIRST_ROM)
    for _, row1, row2, enum_name in rows[:gen2_start] if gen == 1 else rows[gen2_start:]:
        if byte0 == row1 and byte1 == row2:
            return enum_name
    return None


def format_bytes(values: Iterable[int]) -> str:
    return " ".join(f"{value:02X}" for value in values)


def format_addresses(addresses: dict[str, int]) -> str:
    return ", ".join(f"{name} ({address:#06x})" for name, address in addresses.items())


def find_party_list_dest(
    rom_bytes: bytes, plist: int, species_addr: int
) -> int | None:
    pattern = bytes([0xCD, plist & 0xFF, plist >> 8, 0x21])
    for address in range(0x4000, 0x8000 - 9):
        if (
            rom_bytes[address : address + 4] == pattern
            and rom_bytes[address + 6] == 0x11
        ):
            hl_value = rom_bytes[address + 4] | (rom_bytes[address + 5] << 8)
            de_value = rom_bytes[address + 7] | (rom_bytes[address + 8] << 8)
            if de_value == species_addr:
                return hl_value
    return None


def emulated_exchange_return(
    pyboy: PyBoy,
    rf,
    ret: int,
    hl: int,
    de: int,
    count: int,
    receive: bytes | None = None,
) -> None:
    if receive is not None:
        for offset, value in enumerate(receive):
            pyboy.memory[(de + offset) & 0xFFFF] = value
    else:
        for offset in range(count):
            pyboy.memory[(de + offset) & 0xFFFF] = 0
    rf.HL = (hl + count) & 0xFFFF
    rf.D = ((de + count) >> 8) & 0xFF
    rf.E = (de + count) & 0xFF
    rf.B = 0
    rf.C = 0
    rf.SP = (rf.SP + 2) & 0xFFFF
    rf.PC = ret


def with_untested_checksum(
    rom_bytes: bytes, rows: list[tuple[int, int, int, str]]
) -> bytes:
    # 0xFD and 0xFE can't go through the checksum packet.
    known = {(row1, row2) for _, row1, row2, _ in rows}
    value = (rom_bytes[0x014E] << 8) | rom_bytes[0x014F]
    while True:
        value = (value + 1) & 0xFFFF
        pair = (value >> 8, value & 0xFF)
        if pair not in known and not {0xFD, 0xFE} & set(pair):
            break
    copy = bytearray(rom_bytes)
    copy[0x014E], copy[0x014F] = pair
    return bytes(copy)


def read_sram(pyboy: PyBoy, rom_bytes: bytes) -> bytes:
    return b"".join(
        bytes(pyboy.memory[bank, address] for address in range(SRAM_START, SRAM_END))
        for bank in range(SRAM_BANKS.get(rom_bytes[0x0149], 0))
    )


def start_with_interrupts(pyboy: PyBoy, pc: int, sp: int) -> None:
    # PyBoy can't set IME, so run ei; jp pc from the unused stack space below sp.
    stub = sp - 0x10
    for offset, value in enumerate((0xFB, 0xC3, pc & 0xFF, pc >> 8)):
        pyboy.memory[stub + offset] = value
    pyboy.register_file.SP = sp
    pyboy.register_file.PC = stub


class PtgbLinkSide:
    """PTGB's side of the link from the checksum packet on, hooked on Serial_ExchangeBytes."""

    def __init__(
        self,
        pyboy: PyBoy,
        result: Result,
        rows: list[tuple[int, int, int, str]],
        rom_bytes: bytes,
        variant: str,
        payload_paths: dict[str, Path],
        mode: str,
        gen: int,
        checksum_hl: int,
        packet_de: int,
        specific_calls: dict[str, int],
        specific_jumps: dict[str, int],
    ) -> None:
        self.pyboy = pyboy
        self.result = result
        self.rows = rows
        self.rom_bytes = rom_bytes
        self.variant = variant
        self.payload_paths = payload_paths
        self.mode = mode
        self.gen = gen
        self.checksum_hl = checksum_hl
        self.packet_de = packet_de
        # Home bank routines the specific payload has to call before its first packet
        self.specific_calls = specific_calls
        # Routines the specific payload has to jump to, found in the game's code
        self.specific_jumps = specific_jumps
        self.missing_calls: dict[str, int] = {}
        self.frame = 0
        self.checksum_frame: int | None = None
        self.serial_calls = 0
        self.checksum_packets = 0
        self.reply: bytes | None = None
        self.specific_sent = False
        self.done = False
        self.sram_before = read_sram(pyboy, rom_bytes) if mode == LINK_UNTESTED else None

    def goal(self) -> str:
        if self.mode == LINK_UNTESTED:
            return "the wait for a reply PTGB doesn't send"
        return "the specific payload packet exchange"

    def checksum_seconds(self) -> float | None:
        if self.checksum_frame is None:
            return None
        return self.checksum_frame / GB_FRAMES_PER_SECOND

    # PyBoy drops exceptions raised in hooks, so a finished run sets done for run_link instead.
    def fail(self, message: str) -> None:
        self.result.add_diag(message)
        self.done = True

    def succeed(self) -> None:
        self.result.passed = True
        self.done = True

    def on_serial(self, _context) -> None:
        if self.done:
            return
        try:
            self.exchange()
        except Exception as exc:
            self.fail(f"harness exception in the serial hook: {type(exc).__name__}: {exc}")

    def exchange(self) -> None:
        rf = self.pyboy.register_file
        memory = self.pyboy.memory
        hl = rf.HL & 0xFFFF
        de = (rf.D << 8) | rf.E
        count = (rf.B << 8) | rf.C
        ret = memory[rf.SP] | (memory[rf.SP + 1] << 8)
        self.serial_calls += 1
        registers = f"HL={hl:#06x} DE={de:#06x} BC={count:#06x}"
        if count == 4 and hl == self.checksum_hl and de == 0xC900:
            self.on_checksum_packet(hl)
            if not self.done:
                emulated_exchange_return(self.pyboy, rf, ret, hl, de, count)
        elif (
            count == 0xFF
            and hl == self.checksum_hl + 4
            and de == 0xC900
            and self.mode == LINK_UNTESTED
            and self.checksum_packets
        ):
            # PTGB ends the link after an unknown checksum, so the Game Boy waits here for good.
            if read_sram(self.pyboy, self.rom_bytes) != self.sram_before:
                self.fail("the save RAM changed before PTGB ended the link")
            else:
                self.succeed()
        elif count == 0xFF and hl == self.checksum_hl + 4 and de == 0xC900 and self.reply is not None:
            reply = self.reply
            self.reply = None
            self.specific_sent = True
            self.check_specific_jumps(reply)
            if self.done:
                return
            self.hook_specific_calls()
            emulated_exchange_return(self.pyboy, rf, ret, hl, de, count, reply[1:256])
        elif count == 0x0C and hl == self.checksum_hl and de == self.packet_de and self.specific_sent:
            if self.missing_calls:
                self.fail(
                    "the specific payload never called "
                    + format_addresses(self.missing_calls)
                    + f"; {self.payload_paths[self.variant].name} may be built for another game"
                )
            else:
                self.result.specific_ok = True
                self.succeed()
        else:
            self.fail(
                f"unexpected serial exchange {registers} after "
                f"{self.checksum_packets} checksum packet(s)"
            )

    def check_specific_jumps(self, payload: bytes) -> None:
        missing = {
            name: address
            for name, address in self.specific_jumps.items()
            if bytes([0xC3, address & 0xFF, address >> 8]) not in payload
        }
        if missing:
            self.fail(
                "the specific payload has no jump to "
                + format_addresses(missing)
                + f"; {self.payload_paths[self.variant].name} may be built for another game"
            )

    def hook_specific_calls(self) -> None:
        self.missing_calls = dict(self.specific_calls)
        for name, address in self.specific_calls.items():
            self.pyboy.hook_register(0, address, self.on_specific_call, name)

    def on_specific_call(self, name: str) -> None:
        self.missing_calls.pop(name, None)

    def on_checksum_packet(self, hl: int) -> None:
        memory = self.pyboy.memory
        preamble, byte0, byte1, sum_byte = (memory[(hl + index) & 0xFFFF] for index in range(4))
        self.checksum_packets += 1
        self.checksum_frame = self.frame
        self.result.exploit_reached = True
        problems = []
        if preamble != 0xFD:
            problems.append(f"checksum packet prefix was {preamble:#04x}, expected 0xFD")
        if (byte0, byte1) != tuple(self.rom_bytes[0x014E:0x0150]):
            problems.append(
                f"checksum bytes {byte0:02X} {byte1:02X} do not match ROM header "
                f"0x014E..0x014F {format_bytes(self.rom_bytes[0x014E:0x0150])}"
            )

        # Same order as LinkConnection::loadCurrGameFromChecksum. A damaged or unknown checksum
        # ends the link with no reply.
        if sum_byte != (byte0 + byte1) & 0x7F:
            problems.append(f"checksum safety byte {sum_byte:02X} invalid for {byte0:02X} {byte1:02X}")
            detected = "DAMAGED"
        else:
            detected = lookup_ptgb_checksum(byte0, byte1, sum_byte, self.rows, self.gen)
            if detected is None:
                detected = "UNTESTED"
            else:
                specific_path = self.payload_paths.get(detected)
                if specific_path is None:
                    problems.append(f"no specific payload path for detected variant {detected}")
                else:
                    self.reply = specific_path.read_bytes()
                    if len(self.reply) != 256:
                        problems.append(
                            f"specific payload {specific_path.name} is {len(self.reply)} bytes, expected 256"
                        )

        expected = "UNTESTED" if self.mode == LINK_UNTESTED else self.variant
        if detected != expected:
            problems.append(f"PTGB checksum lookup returned {detected}, expected {expected}")
        self.result.detected = detected
        self.result.checksum_ok = not problems
        for problem in problems:
            self.fail(problem)


def serial_interrupt_handler(rom_bytes: bytes) -> int:
    """Read the target of the `jp nn` at the serial interrupt vector."""
    if rom_bytes[0x58] != 0xC3:
        raise ValueError(f"serial interrupt vector 0x0058 holds {rom_bytes[0x58]:#04x}, not jp nn")
    return rom_bytes[0x59] | (rom_bytes[0x5A] << 8)


def rom_bank_address(rom_bytes: bytes) -> int:
    """Read hROMBank from the bank switch at rst $10, `ldh [nn], a`."""
    if rom_bytes[0x10] != 0xE0:
        raise ValueError("rst $10 does not start with ldh [hROMBank], a")
    return 0xFF00 | rom_bytes[0x11]


def serial_status_address(rom_bytes: bytes) -> int:
    """Read hSerialConnectionStatus from the serial interrupt's `ldh a, [nn] / inc a`."""
    handler = serial_interrupt_handler(rom_bytes)
    match = re.search(rb"\xF0(.)\x3C", rom_bytes[handler : handler + 0x40], re.S)
    if match is None:
        raise ValueError(f"no connection status check in the serial interrupt at {handler:#06x}")
    return 0xFF00 | match.group(1)[0]


def connect_link(pyboy: PyBoy, status_address: int) -> None:
    # PTGB has the clock
    pyboy.memory[status_address] = 0x01
    pyboy.memory[SERIAL_CONTROL] = SERIAL_START


def clock_byte(pyboy: PyBoy) -> None:
    # PTGB never stops sending bytes, so serial interrupts keep coming while the payload starts.
    # PyBoy has no external clock, so finish the transfer here.
    if pyboy.memory[SERIAL_CONTROL] & SERIAL_START:
        pyboy.memory[SERIAL_DATA] = 0x00
        pyboy.memory[SERIAL_CONTROL] = 0x00
        pyboy.memory[INTERRUPT_FLAG] |= SERIAL_INTERRUPT


def run_link(pyboy: PyBoy, side: PtgbLinkSide, frames: int, press_a: bool = False) -> int:
    for frame in range(frames):
        side.frame = frame
        clock_byte(pyboy)
        if press_a:
            if frame % 2 == 0:
                pyboy.button_press("a")
            else:
                pyboy.button_release("a")
        pyboy.tick(1, False)
        if side.done:
            return frame + 1
    return frames


def discover_roms(cli_paths: list[str]) -> list[Path]:
    """Expand ROM files and directories, defaulting to PTGB_ROM_PATH plus the repo root."""
    if cli_paths:
        sources = [Path(raw).expanduser() for raw in cli_paths]
    else:
        env_value = os.environ.get(ROM_PATH_ENV, "")
        sources = [
            Path(raw).expanduser() for raw in env_value.split(os.pathsep) if raw
        ]
        sources.append(REPO_ROOT)

    found: dict[Path, Path] = {}
    for source in sources:
        if source.is_dir():
            candidates = [
                candidate
                for candidate in sorted(source.iterdir())
                if candidate.is_file() and candidate.suffix.lower() in ROM_SUFFIXES
            ]
        elif source.is_file():
            candidates = [source]
        else:
            print(f"Warning: ROM path {source} does not exist, skipping.", file=sys.stderr)
            continue
        for candidate in candidates:
            found.setdefault(candidate.resolve(), candidate)
    return list(found.values())


def boot_pyboy(rom_bytes: bytes, boot_frames: int = 150) -> PyBoy:
    from pyboy import PyBoy

    # Booted from memory, PyBoy loads no .ram or .rtc file from next to the ROM.
    # It prints its INFO messages at every log level.
    with contextlib.redirect_stdout(io.StringIO()):
        pyboy = PyBoy(io.BytesIO(rom_bytes), window="null", sound_emulated=False, log_level="ERROR")
    pyboy.set_emulation_speed(0)
    for _ in range(boot_frames):
        pyboy.tick(1, False)
    return pyboy


def run_gen1(
    variant: str,
    rom_bytes: bytes,
    result: Result,
    rows: list[tuple[int, int, int, str]],
    payload_paths: dict[str, Path],
    universal_bytes: bytes,
    pccs: dict[str, dict[str, int]],
    mode: str = LINK_NORMAL,
) -> None:
    stem, name_len = GEN1_META[variant]
    try:
        symbols = gen1_symbols(variant, stem, rom_bytes, pccs)
        specific_jumps = gen1_specific_jumps(symbols, rom_bytes)
        serial_status = serial_status_address(rom_bytes)
    except (KeyError, OSError, ValueError) as exc:
        result.add_diag(f"cannot resolve link symbols for {variant}: {exc}")
        return

    plist = symbols["TradeCenter_PrintPartyListNames"]
    name_addr = symbols["wLinkEnemyTrainerName"]
    serial_buffer = symbols["wSerialEnemyDataBlock"]
    count_addr = symbols["wEnemyPartyCount"]
    species_addr = symbols["wEnemyPartySpecies"]
    hdr_ptr = symbols["wTrainerHeaderPtr"]
    link_state = symbols["wLinkState"]
    rng_block = symbols["wSerialOtherGameboyRandomNumberListBlock"]
    serial_entry = symbols["Serial_ExchangeBytes"]
    serial_hook_addr = serial_entry + 4
    sram_checksum_addr = symbols["sMainDataCheckSum"]
    loaded_bank_addr = symbols["hLoadedROMBank"]

    dest_hl = find_party_list_dest(rom_bytes, plist, species_addr)
    if dest_hl is None:
        result.add_diag(
            f"could not locate TradeCenter_PrintPartyListNames call site in bank 1 "
            f"(plist={plist:#06x}, species={species_addr:#06x})"
        )
        return

    if len(universal_bytes) != 636:
        result.add_diag(
            f"unexpected Gen 1 universal payload size {len(universal_bytes)} (expected 636)"
        )
        return

    pyboy = None
    try:
        pyboy = boot_pyboy(rom_bytes)
        rf = pyboy.register_file

        # Make the empty SRAM pass LoadMainData checksums (sum of zero bytes is 0,
        # complemented checksum is 0xFF) so ReloadCurrentBox returns to the payload.
        try:
            pyboy.memory[1, sram_checksum_addr] = 0xFF
        except Exception as exc:
            result.add_diag(f"failed to set SRAM checksum byte: {exc}")

        pyboy.memory[0x2000] = 1
        pyboy.memory[loaded_bank_addr] = 1
        pyboy.memory[0xFFFF] = 0x0D

        for address in range(0xC3A0, 0xC507):  # wTileMap
            pyboy.memory[address] = 0xAA
        pyboy.memory[0xC507] = 0x7F

        for offset in range(7):
            pyboy.memory[rng_block + offset] = 0xFD
        for offset in range(10):
            pyboy.memory[rng_block + 7 + offset] = universal_bytes[offset]
        pyboy.memory[rng_block + 17] = 0xFE

        # Serial_ExchangeBytes doesn't store the first preamble byte of a block.
        for offset in range(424):
            pyboy.memory[serial_buffer + offset] = universal_bytes[11 + offset]
        patch_list = universal_bytes[437:].ljust(200, b"\x00")
        for offset, value in enumerate(patch_list):
            pyboy.memory[0xC5D0 + offset] = value  # wSerialEnemyMonsPatchList

        # Simulate the game's copy from the received stream into wLinkEnemyTrainerName
        # and the enemy party area.
        cursor = serial_buffer + 3
        while True:
            value = pyboy.memory[cursor]
            cursor += 1
            if value not in (0x00, 0xFD, 0xFE):
                break
        cursor -= 1

        destination = name_addr
        remaining = name_len
        while remaining > 0:
            value = pyboy.memory[cursor]
            cursor += 1
            if value == 0xFE:
                continue
            pyboy.memory[destination] = value
            destination += 1
            remaining -= 1

        destination = count_addr
        remaining = hdr_ptr - count_addr
        while remaining > 0:
            value = pyboy.memory[cursor]
            cursor += 1
            if value == 0xFE:
                continue
            pyboy.memory[destination] = value
            destination += 1
            remaining -= 1

        # The game puts the 0xFE bytes back into the enemy party, at the offsets in the patch list's two parts.
        patched = species_addr + 7  # wEnemyMons
        parts = 2
        for value in patch_list:
            if value == 0xFF:
                parts -= 1
                if parts == 0:
                    break
                patched += 0xFC
            elif value not in (0x00, 0xFD, 0xFE):
                pyboy.memory[patched + value - 1] = 0xFE

        for address in range(0xC6E8, 0xC6E8 + 1300):  # wOverworldMap
            pyboy.memory[address] = 0x0E
        block20 = [
            0x1B, 0x1E, 0x13, 0x1E, 0x17, 0x0A, 0x10, 0x1F, 0x12, 0x0A,
            0x20, 0x21, 0x1C, 0x22, 0x23, 0x0A, 0x18, 0x19, 0x1A, 0x0A,
        ]
        for row in range(4):
            for col in range(5):
                pyboy.memory[0xC6E8 + 36 + row * 11 + col] = block20[row * 5 + col]

        pyboy.memory[link_state] = 0x32
        connect_link(pyboy, serial_status)
        rf.HL = dest_hl
        rf.D = species_addr >> 8
        rf.E = species_addr & 0xFF
        rf.B = 0
        rf.C = 0
        start_with_interrupts(pyboy, plist, GEN1_PARTY_LIST_SP)

        side = PtgbLinkSide(
            pyboy,
            result,
            rows,
            rom_bytes,
            variant,
            payload_paths,
            mode,
            gen=1,
            checksum_hl=0xC6D0,
            packet_de=0xC6DC,
            specific_calls={name: symbols[name] for name in GEN1_SPECIFIC_CALLS if name in symbols},
            specific_jumps=specific_jumps,
        )
        pyboy.hook_register(0, serial_hook_addr, side.on_serial, None)
        frame_count = run_link(pyboy, side, 220, press_a=variant in GEN1_PRESS_A_VARIANTS)
        result.checksum_seconds = side.checksum_seconds()

        if not side.done:
            result.add_diag(
                f"did not reach {side.goal()} after {frame_count} frames; "
                f"serial calls={side.serial_calls}, final PC={rf.PC:#06x} "
                f"SP={rf.SP:#06x}, C607={pyboy.memory[0xC607]:#04x}"
            )
    except Exception as exc:
        result.add_diag(f"harness exception: {type(exc).__name__}: {exc}")
    finally:
        if pyboy is not None:
            pyboy.stop(save=False)


def build_gen2_stream(universal_bytes: bytes, japanese: bool) -> tuple[bytes, bytes]:
    """Lay the stream out like the game has it when it prints the partner's name.

    The Japanese names are 5 bytes shorter, so there's more space between the name and the rest of the party.
    """
    raw_party = universal_bytes[10:460]
    patch_list = universal_bytes[461 if japanese else 462 :].ljust(200, b"\x00")
    gap = 13 if japanese else 8

    skip = 0
    while skip < len(raw_party) and raw_party[skip] in (0x00, 0xFD, 0xFE):
        skip += 1
    copied: list[int] = []
    for value in raw_party[skip:]:
        if value == 0xFE:
            continue
        copied.append(value)
        if len(copied) == 441:
            break
    if len(copied) != 441:
        raise ValueError(f"Gen 2 party stream decoded to {len(copied)} bytes, expected 441")

    stream = bytes(copied[:21]) + b"\x4E" * gap + bytes(copied[21:])
    return stream, patch_list


def run_gen2(
    variant: str,
    rom_bytes: bytes,
    result: Result,
    rows: list[tuple[int, int, int, str]],
    payload_paths: dict[str, Path],
    universal_bytes: bytes,
    pccs: dict[str, dict[str, int]],
    mode: str = LINK_NORMAL,
) -> None:
    meta = GEN2_META[variant]
    try:
        if "pccs" in meta:
            values = pccs_entry(pccs, *meta["pccs"])
            serial_target = values["Serial_ExchangeBytes"] & 0xFFFF
            patch_addr = wram_address(values["wSerialEnemyMonsPatchList"])
            stack = wram_address(values["stack_overwrite_location"])
        else:
            serial_target = serial_interrupt_handler(rom_bytes) + meta["serial_offset"]
            patch_addr = meta["patch_addr"]
            stack = meta["stack"]
        symbols = load_incsym(meta["stem"])
        place_string = symbols["PlaceString"]
        options_addr = symbols["wOptions"]
        name_bank, name_addr, name_dest = find_partner_name_call(rom_bytes, place_string, symbols["wTilemap"])
        serial_status = serial_status_address(rom_bytes)
        rom_bank = rom_bank_address(rom_bytes)
        specific_calls = {name: symbols[name] for name in GEN2_SPECIFIC_CALLS}
    except (KeyError, OSError, ValueError) as exc:
        result.add_diag(f"cannot resolve link symbols for {variant}: {exc}")
        return

    if len(universal_bytes) != 660:
        result.add_diag(
            f"unexpected Gen 2 universal payload size {len(universal_bytes)} (expected 660)"
        )
        return

    try:
        stream, patch_list = build_gen2_stream(universal_bytes, japanese="_JP" in variant)
    except ValueError as exc:
        result.add_diag(str(exc))
        return

    pyboy = None
    try:
        pyboy = boot_pyboy(rom_bytes)
        rf = pyboy.register_file

        pyboy.memory[0xFFFF] = 0x1D

        pyboy.memory[options_addr] = (pyboy.memory[options_addr] | 0x10) & 0xFF

        for offset, value in enumerate(stream):
            pyboy.memory[name_addr + offset] = value
        for offset, value in enumerate(patch_list):
            pyboy.memory[patch_addr + offset] = value

        side = PtgbLinkSide(
            pyboy,
            result,
            rows,
            rom_bytes,
            variant,
            payload_paths,
            mode,
            gen=2,
            checksum_hl=0xC8D0,
            packet_de=0xC8DC,
            specific_calls=specific_calls,
            specific_jumps={},
        )
        pyboy.hook_register(0, serial_target, side.on_serial, None)

        pyboy.memory[0x2000] = name_bank
        pyboy.memory[rom_bank] = name_bank
        connect_link(pyboy, serial_status)

        rf.HL = name_dest
        rf.D = name_addr >> 8
        rf.E = name_addr & 0xFF
        start_with_interrupts(pyboy, place_string, stack)

        frame_count = run_link(pyboy, side, 160)
        result.checksum_seconds = side.checksum_seconds()

        if not side.done:
            result.add_diag(
                f"did not reach {side.goal()} after {frame_count} frames; "
                f"serial calls={side.serial_calls}, final PC={rf.PC:#06x} "
                f"SP={rf.SP:#06x}"
            )
    except Exception as exc:
        result.add_diag(f"harness exception: {type(exc).__name__}: {exc}")
    finally:
        if pyboy is not None:
            pyboy.stop(save=False)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help=(
            f"ROM files or directories to test. Defaults to the entries of "
            f"{ROM_PATH_ENV} plus the ROMs in the repository root."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print progress for each ROM before running it.",
    )
    args = parser.parse_args()
    warnings.filterwarnings("ignore", message="Using SDL2 binaries from pysdl2-dll")

    try:
        import pyboy  # noqa: F401
    except ImportError as exc:
        print(
            f"Cannot import PyBoy ({exc}). Install {REQUIREMENTS.relative_to(REPO_ROOT)}.",
            file=sys.stderr,
        )
        return 2

    try:
        rows, variant_to_payload_enum = load_link_tables()
        payload_paths_by_enum = load_payload_paths()
        pccs = load_pccs_rom_values()
        gen1_universal = GEN1_UNIVERSAL.read_bytes()
        gen2_universal = GEN2_UNIVERSAL.read_bytes()
    except (OSError, ValueError) as exc:
        print(f"Failed to load the PTGB tables or payload build artifacts: {exc}", file=sys.stderr)
        return 2
    payload_path_by_variant = {
        variant: payload_paths_by_enum[payload_enum]
        for variant, payload_enum in variant_to_payload_enum.items()
        if payload_enum in payload_paths_by_enum
    }

    rom_paths = discover_roms(args.paths)
    if not rom_paths:
        print(
            f"No .gb/.gbc ROMs found. Pass ROM files or directories, or set "
            f"{ROM_PATH_ENV}.",
            file=sys.stderr,
        )
        return 2

    results: list[Result] = []
    rom_by_variant: dict[str, bytes] = {}
    total_start = time.perf_counter()

    for rom_path in rom_paths:
        try:
            rom_bytes = rom_path.read_bytes()
            if len(rom_bytes) < 0x0150:
                raise ValueError(f"{len(rom_bytes)} bytes is too short for a Game Boy ROM header")
            declared_size = 0x8000 << rom_bytes[0x0148]
            if len(rom_bytes) < declared_size:
                raise ValueError(
                    f"{len(rom_bytes)} bytes is too short for the {declared_size} bytes "
                    f"its header declares"
                )
        except (OSError, ValueError) as exc:
            result = Result(rom_path.name, "-", "UNREADABLE")
            result.add_diag(f"cannot read ROM: {exc}")
            results.append(result)
            continue

        variant, triple = find_header_variant(rom_bytes, rows)
        header_text = format_bytes(triple)
        if variant is None:
            result = Result(rom_path.name, header_text, "UNSUPPORTED")
            result.add_diag("header bytes not present in GameBoyROMChecksumTable")
            results.append(result)
            continue

        rom_by_variant.setdefault(variant, rom_bytes)
        result = Result(rom_path.name, header_text, variant)
        if args.verbose:
            print(f"Testing {rom_path.name} ({variant})...", flush=True)

        if variant in GEN1_META:
            run_gen1(
                variant,
                rom_bytes,
                result,
                rows,
                payload_path_by_variant,
                gen1_universal,
                pccs,
            )
        elif variant in GEN2_META:
            run_gen2(
                variant,
                rom_bytes,
                result,
                rows,
                payload_path_by_variant,
                gen2_universal,
                pccs,
            )
        else:
            result.add_diag(f"no emulator harness configured for variant {variant}")

        results.append(result)

    skipped_cases = []
    for variant in UNTESTED_VARIANTS:
        label = f"{variant} {UNTESTED_LABEL}"
        if variant not in rom_by_variant:
            skipped_cases.append(label)
            continue
        rom_bytes = with_untested_checksum(rom_by_variant[variant], rows)
        result = Result(label, format_bytes(header_triple(rom_bytes)), variant)
        if args.verbose:
            print(f"Testing {result.rom}...", flush=True)
        if variant in GEN1_META:
            run_gen1(
                variant,
                rom_bytes,
                result,
                rows,
                payload_path_by_variant,
                gen1_universal,
                pccs,
                LINK_UNTESTED,
            )
        else:
            run_gen2(
                variant,
                rom_bytes,
                result,
                rows,
                payload_path_by_variant,
                gen2_universal,
                pccs,
                LINK_UNTESTED,
            )
        results.append(result)

    headers = [
        "ROM",
        "Header",
        "Expected",
        "Detected",
        "Exploit",
        "Checksum",
        "Specific",
        "To checksum",
        "Result",
    ]
    display_rows = []
    for result in results:
        display_rows.append(
            [
                result.rom,
                result.header,
                result.expected,
                result.detected,
                "yes" if result.exploit_reached else "no",
                "yes" if result.checksum_ok else "no",
                "yes" if result.specific_ok else "no",
                "-" if result.checksum_seconds is None else f"{result.checksum_seconds:.2f} s",
                "PASS" if result.passed else "FAIL",
            ]
        )

    widths = [len(header) for header in headers]
    for row in display_rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))

    def print_row(row: list[str]) -> None:
        print(
            "  ".join(value.ljust(widths[index]) for index, value in enumerate(row)).rstrip()
        )

    print()
    print_row(headers)
    print_row(["-" * width for width in widths])
    for row in display_rows:
        print_row(row)

    failures = [result for result in results if not result.passed]
    if failures:
        print()
        print("Failure diagnostics:")
        for result in failures:
            print(f"- {result.rom} ({result.expected})")
            for diagnostic in result.diagnostics:
                print(f"    {diagnostic}")

    if skipped_cases:
        print()
        print("Skipped, no ROM given for: " + "; ".join(skipped_cases))

    timed = [result for result in results if result.checksum_seconds is not None and result.passed]
    if timed:
        slowest = max(timed, key=lambda result: result.checksum_seconds)
        print()
        print(f"Slowest checksum packet: {slowest.checksum_seconds:.2f} s ({slowest.rom})")

    passed = sum(1 for result in results if result.passed)
    print()
    print(
        f"{passed}/{len(results)} ROMs passed in {time.perf_counter() - total_start:.1f}s"
    )
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
