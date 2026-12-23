"""Checks of test_payloads.py's ROM scans on made-up ROM bytes, without ROMs or PyBoy."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import test_payloads as tp

PLACE_STRING = 0x1078
DELAY3 = 0x3DD7
TILEMAP = 0xC4A0


def blank_rom() -> bytearray:
    return bytearray(2 * tp.ROM_BANK_SIZE)


def place_string_call(hl: int, de: int) -> bytes:
    return bytes([0x21, hl & 0xFF, hl >> 8, 0x11, de & 0xFF, de >> 8, 0xCD, PLACE_STRING & 0xFF, PLACE_STRING >> 8])


def place_string_and_delay3(hram: int) -> bytes:
    return bytes([0xCD, PLACE_STRING & 0xFF, PLACE_STRING >> 8, 0x3E, 0x01, 0xE0, hram, 0xC3, DELAY3 & 0xFF, DELAY3 >> 8])


class PartnerNameCallTest(unittest.TestCase):
    def test_call_before_the_players_is_skipped(self) -> None:
        rom = blank_rom()
        calls = (
            place_string_call(TILEMAP + 100, 0xD000)
            + place_string_call(TILEMAP + 1, 0xD100)
            + place_string_call(TILEMAP + 21, 0xD200)
        )
        rom[0x5000 : 0x5000 + len(calls)] = calls
        self.assertEqual(tp.find_partner_name_call(bytes(rom), PLACE_STRING, TILEMAP), (1, 0xD200, TILEMAP + 21))

    def test_player_call_below_the_top_rows(self) -> None:
        rom = blank_rom()
        calls = place_string_call(TILEMAP + 100, 0xD100) + place_string_call(TILEMAP + 121, 0xD200)
        rom[0x5000 : 0x5000 + len(calls)] = calls
        with self.assertRaises(ValueError):
            tp.find_partner_name_call(bytes(rom), PLACE_STRING, TILEMAP)


class PlaceStringAndDelay3Test(unittest.TestCase):
    symbols = {"PlaceString": PLACE_STRING, "Delay3": DELAY3}

    def test_found_in_bank_1(self) -> None:
        rom = blank_rom()
        rom[0x4100:0x410A] = place_string_and_delay3(0xBA)
        self.assertEqual(tp.gen1_specific_jumps(self.symbols, bytes(rom)), {"PlaceStringAndDelay3": 0x4100})

    def test_missing(self) -> None:
        with self.assertRaises(ValueError):
            tp.find_place_string_and_delay3(bytes(blank_rom()), self.symbols)

    def test_twice_in_bank_1(self) -> None:
        rom = blank_rom()
        rom[0x4100:0x410A] = place_string_and_delay3(0xBA)
        rom[0x6000:0x600A] = place_string_and_delay3(0xBA)
        with self.assertRaises(ValueError):
            tp.find_place_string_and_delay3(bytes(rom), self.symbols)


class SerialInterruptTest(unittest.TestCase):
    def test_handler(self) -> None:
        rom = blank_rom()
        rom[0x58:0x5B] = b"\xC3\x00\x21"
        self.assertEqual(tp.serial_interrupt_handler(bytes(rom)), 0x2100)

    def test_handler_without_jp(self) -> None:
        rom = blank_rom()
        rom[0x58:0x5B] = b"\xC9\x00\x21"
        with self.assertRaises(ValueError):
            tp.serial_interrupt_handler(bytes(rom))

    def test_status_address(self) -> None:
        rom = blank_rom()
        rom[0x58:0x5B] = b"\xC3\x00\x21"
        rom[0x2108:0x210B] = b"\xF0\xCB\x3C"
        self.assertEqual(tp.serial_status_address(bytes(rom)), 0xFFCB)

    def test_japanese_gen2_stops_before_booting(self) -> None:
        result = tp.Result("synthetic.gbc", "-", "GOLD_JP_v0")
        with mock.patch.object(tp, "boot_pyboy", side_effect=AssertionError("PyBoy booted")):
            tp.run_gen2("GOLD_JP_v0", bytes(blank_rom()), result, [], {}, b"", {})
        self.assertEqual(len(result.diagnostics), 1)
        self.assertIn("0x0058", result.diagnostics[0])


class RomBankAddressTest(unittest.TestCase):
    def test_ldh(self) -> None:
        rom = blank_rom()
        rom[0x10:0x12] = b"\xE0\x9F"
        self.assertEqual(tp.rom_bank_address(bytes(rom)), 0xFF9F)

    def test_other_opcode(self) -> None:
        rom = blank_rom()
        rom[0x10:0x12] = b"\xEA\x9F"
        with self.assertRaises(ValueError):
            tp.rom_bank_address(bytes(rom))


class ClockByteTest(unittest.TestCase):
    def test_external_clock_finishes(self) -> None:
        memory = {tp.SERIAL_DATA: 0x55, tp.SERIAL_CONTROL: 0x80, tp.INTERRUPT_FLAG: 0xE1}
        tp.clock_byte(SimpleNamespace(memory=memory))
        self.assertEqual(memory, {tp.SERIAL_DATA: 0x00, tp.SERIAL_CONTROL: 0x00, tp.INTERRUPT_FLAG: 0xE9})


if __name__ == "__main__":
    unittest.main()
