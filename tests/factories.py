from datetime import date

from tally.domain import Channel, Direction, Item, Source


def ledger(id, amount, d, ref=None, direction=Direction.CREDIT, channel=Channel.PSP, narration=""):
    return Item(f"ledger:{id}", Source.LEDGER, amount, "INR", direction, d, ref, narration, channel=channel)


def psp(id, amount, d, order, settlement="SETL000001", fee=0):
    return Item(f"psp:{id}", Source.PSP, amount, "INR", Direction.CREDIT, d, order, id, settlement, Channel.PSP, fee)


def bank(id, amount, d, ref=None, direction=Direction.CREDIT, narration=""):
    return Item(f"bank:{id}", Source.BANK, amount, "INR", direction, d, ref, narration)


MON = date(2026, 9, 7)  # a Monday
