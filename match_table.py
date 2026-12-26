"""LINE reply matching for the existing table. No wallet, settlement or player notifications."""
import base64
import hashlib
import json
import os
import re
import time
import unicodedata
from contextlib import closing
from flask import request, jsonify

CHASE_ALIASES = ["ชล", "ช่างไล่","ใล่","ช่างใล่", "ล", "ไล","ไล่"]

RETREAT_ALIASES = ["ชถ", "ชย", "ยั่ง", "ถอย", "ช่างรับ", "รับช่าง","รับ", "ช่างถอย", "ยั้ง", "ช่างยั้ง", "ย", "ถ"]

ALL_PLAY_ALIASES = sorted(CHASE_ALIASES + RETREAT_ALIASES, key=len, reverse=True)

NO_WIN_ALIASES = ["ช่างไม่ชนะ", "ช่างบ่ชนะ", "ช่างบ้ชนะ"]

ONLY_LOSE_ALIASES = ["ช่างแพ้"]

ALL_SPECIAL_PLAY_ALIASES = sorted(NO_WIN_ALIASES + ONLY_LOSE_ALIASES, key=len, reverse=True)

PRICE_BOUND_ADJUST_PREFIXES = {
    # ก / เกิบ = ปรับเลขหน้าเท่านั้น
    "ก": "min",
    "เกิบ": "min",
    # ม / หมวก = ปรับเลขหลังเท่านั้น
    "ม": "max",
    "หมวก": "max",
    # กม = ปรับทั้งเลขหน้าและเลขหลัง เช่น กม+5ล500 = +5ล500
    # เพิ่มไว้เพื่อรองรับรูปแบบที่ลูกค้าพิมพ์จริงในกลุ่ม
    "กม": "both",
}

PRICE_BOUND_ADJUST_PREFIX_PATTERN = "|".join(
    re.escape(x) for x in sorted(PRICE_BOUND_ADJUST_PREFIXES, key=len, reverse=True)
)

PLAY_COMMAND_TRANSLATION = str.maketrans({
    "๐": "0", "๑": "1", "๒": "2", "๓": "3", "๔": "4",
    "๕": "5", "๖": "6", "๗": "7", "๘": "8", "๙": "9",
    "０": "0", "１": "1", "２": "2", "３": "3", "４": "4",
    "５": "5", "６": "6", "７": "7", "８": "8", "９": "9",
    "＋": "+", "－": "-", "−": "-", "–": "-", "—": "-", "／": "/",
})

def compact_play_command_text(text) -> str:
    """ลบช่องว่างทุกแบบในคำสั่งเล่น/ติด และ normalize ตัวเลขก่อนเข้า regex"""
    value = str(text or "").strip().translate(PLAY_COMMAND_TRANSLATION)
    return re.sub(r"[\s\u200b\u200c\u200d\ufeff]+", "", value)

def normalize_side(alias: str) -> str:
    if alias in CHASE_ALIASES:
        return "ชนะ"
    if alias in RETREAT_ALIASES:
        return "แพ้"
    if alias in NO_WIN_ALIASES:
        return "ช่างไม่ชนะ"
    if alias in ONLY_LOSE_ALIASES:
        return "ช่างแพ้"
    return ""

def two_digit_token_to_offset(token) -> int:
    """
    แปลงเลข 2 ตัว/เลขย่อเป็น offset จากฐานเริ่มต้น
    - 30 -> 30
    - 70 -> 70
    - 3  -> 30
    - 7  -> 70
    - 00 -> 0
    """
    raw = str(token or "").strip()
    if not re.fullmatch(r"\d{1,2}", raw):
        raise ValueError("invalid two digit token")
    if len(raw) == 1:
        return int(raw) * 10
    return int(raw)

def parse_open_command(text):
    """
    รับคำสั่งเปิดรอบ:
    - เปิด ชื่อค่าย               => (camp_name, None, None)
    - เปิด ชื่อค่าย 285-305       => (camp_name, 285, 305)
    - เปิด ชื่อค่าย 320           => (camp_name, 320, 320)
    คืน (camp_name, base_min, base_max) หรือ None
    """
    raw = text.strip()
    # รูปแบบมีราคากลางแบบช่วง: เปิด <ชื่อค่าย> <min>-<max>
    m = re.match(r"^เปิด\s+(.+?)\s+(\d+)\s*[-/]\s*(\d+)$", raw)
    if m:
        camp_name = m.group(1).strip()
        a, b = int(m.group(2)), int(m.group(3))
        if a > b:
            a, b = b, a
        return (camp_name, a, b)
    # รูปแบบราคาเดียว 3 หลัก: เปิด <ชื่อค่าย> 320
    m = re.match(r"^เปิด\s+(.+?)\s+(\d{3})$", raw)
    if m:
        camp_name = m.group(1).strip()
        price = int(m.group(2))
        return (camp_name, price, price)
    # รูปแบบไม่มีราคา: เปิด <ชื่อค่าย>
    m = re.match(r"^เปิด\s+(.+)$", raw)
    if m:
        return (m.group(1).strip(), None, None)
    return None

def parse_offer(text):
    """
    ตัวอย่างที่รับได้

    แบบอิงราคาช่างแอดมิน:
    ชล500 / ล500 / ไล่500
    ชถ500 / ถ500 / ย500 / ยั่ง500 / ถอย500 / ช่างรับ500 / รับช่าง500 / ช่างถอย500
    +5ชล500 / -5ถ500  = ขยับทั้งช่วงราคา เช่น 330-360 -> 335-365

    แบบขยับเฉพาะเลขหน้า/เลขหลังของราคาช่าง:
    ก+5ล100 / เกิบ+5ล100 = ขยับเลขหน้า เช่น 330-360 -> 335-360
    ม+5ล100 / หมวก+5ล100 = ขยับเลขหลัง เช่น 330-360 -> 330-365
    กม+5ล100 / กม-5ถ100 = ขยับทั้งช่วงราคา เช่น 330-360 -> 335-365 หรือ 325-355
    ม-5ถ100 / ก-5ถ100 ก็ใช้ได้
    ก+5ม-10ล100 / เกิบ-5หมวก+10ย100 = ปรับเลขหน้าและเลขหลังคนละค่าในแผลเดียว
    - ถ้าเลขหน้า = เลขหลัง เช่น 315-315 ให้ถือเป็นราคาแผลเดียว 315
    - ถ้าเกิบ/เลขหน้า มากกว่าหมวก/เลขหลัง ให้ตีจาวและคืนยอดหลังสรุปผล
    - เกิบ/ก ต้องอยู่หน้าหมวก/ม เท่านั้น

    แบบเล่นพิเศษไม่มีจาวในช่วงราคา:
    ช่างไม่ชนะ100 / ช่างบ่ชนะ100 / ช่างบ้ชนะ100
      = ผู้โพสต์ชนะเมื่อผลไม่เกินเลขหลังของราคาช่าง, อีกฝั่งชนะเมื่อผลเกินเลขหลัง
    ช่างแพ้100
      = ผู้โพสต์ชนะเฉพาะเมื่อผลต่ำกว่าเลขหน้าของราคาช่าง, อีกฝั่งชนะเมื่อผลตั้งแต่เลขหน้าขึ้นไป

    แบบราคาเล่นเลข 2 ตัว ต้องรอแอดมินแจ้ง เริ่มต้น1/2/3 หลังราคาช่าง:
    30-70ล500 / 3-7ล500 / 4-7ล500 / 50-00ล500 / 60-10ล500
    ตัวอย่าง เริ่มต้น3: 30-70 = 330-370, 3-7 = 330-370, 50-00 = 350-400

    แบบราคาเล่นเฉพาะแบบช่วงเลข 3 ตัว:
    330-360ล500 / 330/360ล500 / ตัว330-360ล500 / ตัว330/360ล500
    330-360ชล500 / 330-360ชถ500
    330-360+5ล500 / 330/360-5ชถ500

    แบบราคาเล่นเฉพาะเลขเดียว 3 ตัว:
    400ชล500 / 400ชถ500 / 400+5ชล500 / 400-5ถ500

    แบบ ชตย = เล่นเฉพาะกรณีช่างไม่มีราคาเท่านั้น:
    330-360ล500 ชตย
    400ชล500 ชตย
    """

    clean = compact_play_command_text(text)
    alias_pattern = "|".join(re.escape(x) for x in ALL_PLAY_ALIASES)
    special_alias_pattern = "|".join(re.escape(x) for x in ALL_SPECIAL_PLAY_ALIASES)
    signed_offset_pattern = r"([+-]\d+)?"

    def offer_dict(*, plus, amount, raw_alias, maker_side, custom_price_min=None, custom_price_max=None,
                   is_custom_price=False, only_when_no_price=False, price_adjust_target=None,
                   price_adjust_min=None, price_adjust_max=None, is_two_digit_price=False,
                   two_digit_min_token=None, two_digit_max_token=None):
        return {
            "plus": plus,
            "amount": amount,
            "raw_alias": raw_alias,
            "maker_side": maker_side,
            "custom_price_min": custom_price_min,
            "custom_price_max": custom_price_max,
            "is_custom_price": is_custom_price,
            "only_when_no_price": only_when_no_price,
            "price_adjust_target": price_adjust_target,
            "price_adjust_min": price_adjust_min,
            "price_adjust_max": price_adjust_max,
            "is_two_digit_price": is_two_digit_price,
            "two_digit_min_token": two_digit_min_token,
            "two_digit_max_token": two_digit_max_token,
        }

    # แบบขยับเลขหน้าและเลขหลังคนละค่าในคำสั่งเดียว: ก+5ม-10ล100 / เกิบ-5หมวก+10ย100
    # เกิบ/ก ต้องอยู่หน้าหมวก/ม เท่านั้น
    m = re.match(rf"^({PRICE_BOUND_ADJUST_PREFIX_PATTERN})([+-]\d+)({PRICE_BOUND_ADJUST_PREFIX_PATTERN})([+-]\d+)({alias_pattern})(\d+)$", clean)
    if m:
        prefix_1, adjust_1, prefix_2, adjust_2, alias, amount = m.group(1), int(m.group(2)), m.group(3), int(m.group(4)), m.group(5), int(m.group(6))
        if PRICE_BOUND_ADJUST_PREFIXES.get(prefix_1) != "min" or PRICE_BOUND_ADJUST_PREFIXES.get(prefix_2) != "max":
            return None
        if amount <= 0:
            return None
        maker_side = normalize_side(alias)
        if not maker_side:
            return None
        return offer_dict(
            plus=0,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
            price_adjust_target="bounds",
            price_adjust_min=adjust_1,
            price_adjust_max=adjust_2,
        )

    # แบบขยับเลขหน้าและเลขหลังคนละค่า + คำสั่งพิเศษ: ก+5ม-10ช่างแพ้100
    m = re.match(rf"^({PRICE_BOUND_ADJUST_PREFIX_PATTERN})([+-]\d+)({PRICE_BOUND_ADJUST_PREFIX_PATTERN})([+-]\d+)({special_alias_pattern})(\d+)$", clean)
    if m:
        prefix_1, adjust_1, prefix_2, adjust_2, alias, amount = m.group(1), int(m.group(2)), m.group(3), int(m.group(4)), m.group(5), int(m.group(6))
        if PRICE_BOUND_ADJUST_PREFIXES.get(prefix_1) != "min" or PRICE_BOUND_ADJUST_PREFIXES.get(prefix_2) != "max":
            return None
        if amount <= 0:
            return None
        maker_side = normalize_side(alias)
        if not maker_side:
            return None
        return offer_dict(
            plus=0,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
            price_adjust_target="bounds",
            price_adjust_min=adjust_1,
            price_adjust_max=adjust_2,
        )

    # แบบขยับเลขหน้า/เลขหลัง/ทั้งช่วง: ก+5ล100 / เกิบ+5ล100 / ม+5ล100 / หมวก+5ล100 / กม+5ล100
    m = re.match(rf"^({PRICE_BOUND_ADJUST_PREFIX_PATTERN})([+-]\d+)({alias_pattern})(\d+)$", clean)
    if m:
        prefix = m.group(1)
        plus = int(m.group(2))
        alias = m.group(3)
        amount = int(m.group(4))

        if amount <= 0:
            return None

        maker_side = normalize_side(alias)
        if not maker_side:
            return None

        return offer_dict(
            plus=plus,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
            price_adjust_target=PRICE_BOUND_ADJUST_PREFIXES.get(prefix),
        )

    # แบบขยับเฉพาะเลขหน้า/เลขหลัง + คำสั่งพิเศษ: เกิบ+5ช่างแพ้100 / หมวก+5ช่างไม่ชนะ100
    m = re.match(rf"^({PRICE_BOUND_ADJUST_PREFIX_PATTERN})([+-]\d+)({special_alias_pattern})(\d+)$", clean)
    if m:
        prefix = m.group(1)
        plus = int(m.group(2))
        alias = m.group(3)
        amount = int(m.group(4))

        if amount <= 0:
            return None

        maker_side = normalize_side(alias)
        if not maker_side:
            return None

        return offer_dict(
            plus=plus,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
            price_adjust_target=PRICE_BOUND_ADJUST_PREFIXES.get(prefix),
        )

    # คำสั่งเล่นพิเศษ: ช่างไม่ชนะ100 / ช่างบ่ชนะ100 / ช่างบ้ชนะ100 / ช่างแพ้100
    m = re.match(rf"^({special_alias_pattern})(\d+)$", clean)
    if m:
        alias = m.group(1)
        amount = int(m.group(2))

        if amount <= 0:
            return None

        maker_side = normalize_side(alias)
        if not maker_side:
            return None

        return offer_dict(
            plus=0,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
        )

    # แบบราคาเล่นเลข 2 ตัว: 30-70ล500 / 3-7ล500 / 50-00ล500 / 60-10ล500
    # ยังไม่แปลงเป็นราคาเต็มตอนโพสต์ ต้องรอแอดมินแจ้ง เริ่มต้น1/2/3 หลังราคาช่าง
    m = re.match(rf"^(?:ตัว)?(\d{{1,2}})[-/](\d{{1,2}})({alias_pattern})(\d+)(ชตย)?$", clean)
    if m:
        min_token = m.group(1)
        max_token = m.group(2)
        alias = m.group(3)
        amount = int(m.group(4))
        only_when_no_price = bool(m.group(5))

        if amount <= 0:
            return None

        try:
            two_digit_token_to_offset(min_token)
            two_digit_token_to_offset(max_token)
        except Exception:
            return None

        maker_side = normalize_side(alias)
        if not maker_side:
            return None

        return offer_dict(
            plus=0,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
            is_custom_price=True,
            only_when_no_price=only_when_no_price,
            is_two_digit_price=True,
            two_digit_min_token=min_token,
            two_digit_max_token=max_token,
        )

    # แบบมีราคาเล่นเฉพาะเป็นช่วง: 330-360ล500 / 330/360ล500 / ตัว330-360ล500
    # ต่อท้าย ชตย ได้เฉพาะแผลราคาเลข เช่น 330-360ล500ชตย
    # บังคับราคาเป็นเลข 3 ตัวเท่านั้น และรองรับตัวคั่น - หรือ /
    m = re.match(rf"^(?:ตัว)?(\d{{3}})[-/](\d{{3}}){signed_offset_pattern}({alias_pattern})(\d+)(ชตย)?$", clean)
    if m:
        custom_min = int(m.group(1))
        custom_max = int(m.group(2))
        plus = int(m.group(3)) if m.group(3) else 0
        alias = m.group(4)
        amount = int(m.group(5))
        only_when_no_price = bool(m.group(6))

        if custom_min > custom_max:
            custom_min, custom_max = custom_max, custom_min

        # + / - หลังช่วงราคา ให้ขยับช่วงราคาทั้งชุด เช่น 330-360-5 = 325-355
        custom_min += plus
        custom_max += plus

        if amount <= 0:
            return None

        maker_side = normalize_side(alias)
        if not maker_side:
            return None

        return offer_dict(
            plus=plus,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
            custom_price_min=custom_min,
            custom_price_max=custom_max,
            is_custom_price=True,
            only_when_no_price=only_when_no_price,
        )

    # แบบราคาเล่นเฉพาะเลขเดียว 3 ตัว: 400ชล500 / 400+5ชล500 / 400-5ถ500
    # ระบบคิดเป็นช่วงเดียว เช่น 400-400; ผลเท่ากับ 400 = จาว, มากกว่า 400 = ชนะ, ต่ำกว่า 400 = แพ้
    m = re.match(rf"^(\d{{3}}){signed_offset_pattern}({alias_pattern})(\d+)(ชตย)?$", clean)
    if m:
        custom_price = int(m.group(1))
        plus = int(m.group(2)) if m.group(2) else 0
        alias = m.group(3)
        amount = int(m.group(4))
        only_when_no_price = bool(m.group(5))

        custom_price += plus

        if amount <= 0:
            return None

        maker_side = normalize_side(alias)
        if not maker_side:
            return None

        return offer_dict(
            plus=plus,
            amount=amount,
            raw_alias=alias,
            maker_side=maker_side,
            custom_price_min=custom_price,
            custom_price_max=custom_price,
            is_custom_price=True,
            only_when_no_price=only_when_no_price,
        )

    # แบบอิงราคาช่างแอดมิน: ชล500 / +5ชล500 / -5ถ500
    m = re.match(rf"^([+-]\d+)?({alias_pattern})(\d+)$", clean)
    if not m:
        return None

    plus = int(m.group(1)) if m.group(1) else 0
    alias = m.group(2)
    amount = int(m.group(3))

    if amount <= 0:
        return None

    maker_side = normalize_side(alias)
    if not maker_side:
        return None

    return offer_dict(
        plus=plus,
        amount=amount,
        raw_alias=alias,
        maker_side=maker_side,
    )

def parse_confirm_command(text):
    """
    รับคำสั่งยืนยันแผล / ติด
    - ต / ติด / ครับ / เค / จ้า / ติดจ้า / ตต / ตด / ตอด / ตอก / จ = ติดเต็มยอดที่เหลือของโพสต์
    - ต300 / ติด300 = ขอเล่นเฉพาะ 300 จากยอดโพสต์
    - 300ต / 300ติด = ขอเล่นเฉพาะ 300 จากยอดโพสต์เช่นกัน
    """
    clean = compact_play_command_text(text)
    clean = clean.replace(".", "")

    confirm_keywords = {
        "ต", "ติด", "ครับ", "เค", "จ้า", "ติดจ้า",
        "ตต", "ตด", "ตอด", "ตอก", "จ", "ติดครับ", "ติดด", "ติก",
        "ตอน","ตาม","แตก","ต้อง","ตัวเอง","ตืด","ตตต","ตื่น","ตัด",
        "ตู้", "ต้น","ชต","จึก","ตึก","ตั้ง",
    }

    if clean in confirm_keywords:
        return {"amount": None}

    # รองรับการติดไม่เต็มยอด เช่น ต300 / ติด300 / 300ต / 300ติด
    m = re.match(r"^(?:ติด|ต)(\d+)$", clean)
    if not m:
        m = re.match(r"^(\d+)(?:ติด|ต)$", clean)
    if not m:
        return None

    amount = int(m.group(1))
    if amount <= 0:
        return None

    return {"amount": amount}

def init_schema(db):
    for sql in (
        """CREATE TABLE IF NOT EXISTS mx_rooms (
           room TEXT PRIMARY KEY, owner TEXT NOT NULL, opened INTEGER NOT NULL,
           camps TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS mx_candidates (
           room TEXT, mid TEXT, names TEXT NOT NULL, PRIMARY KEY(room,mid))""",
        """CREATE TABLE IF NOT EXISTS mx_review (
           event TEXT PRIMARY KEY, owner TEXT NOT NULL, payload TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS mx_review_owner ON mx_review(owner)",
        """CREATE TABLE IF NOT EXISTS mx_lists (
           room TEXT PRIMARY KEY, stamp INTEGER NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS mx_commands (
           room TEXT, mid TEXT, PRIMARY KEY(room,mid))""",
        """CREATE TABLE IF NOT EXISTS mx_nodes (
           room TEXT, mid TEXT, sender TEXT NOT NULL, name TEXT NOT NULL, stamp INTEGER,
           parent TEXT, state TEXT NOT NULL, amount INTEGER, post TEXT, camp TEXT,
           label TEXT, side TEXT, PRIMARY KEY(room,mid))""",
        "CREATE INDEX IF NOT EXISTS mx_parent ON mx_nodes(room,parent,state)",
        "CREATE INDEX IF NOT EXISTS mx_unresolved ON mx_nodes(room,stamp) WHERE state='waiting'",
        "CREATE INDEX IF NOT EXISTS mx_post ON mx_nodes(room,post,state,sender)",
        """CREATE TABLE IF NOT EXISTS mx_queue (
           seq INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL,
           event TEXT UNIQUE NOT NULL, payload TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS mx_owner ON mx_queue(owner,seq)",
    ):
        db.execute(sql)


def _safe(s):
    # Names are plain text even in the legacy website's HTML-based print previews.
    s = re.sub(r'[\x00-\x1f\u2028\u2029\u202a-\u202e\u2066-\u2069]', ' ', s)
    return ' '.join(s.split()).translate(str.maketrans('<>"\'\x60\\', '‹›”’′＼'))[:100]


def _norm(s):
    return re.sub(r'[\s\u200b\u200c\u200d\ufeff]+', '', unicodedata.normalize('NFC',s)).lower()


# OG-AUTO's find_camp_in_text matches parts of open camp names, ignoring
# Thai combining marks. Split the actual message instead of enumerating all
# substrings of every camp. Only accept a split if parse_offer accepts the rest.
_THAI_MARKS = re.compile(r'[\u0e31\u0e34-\u0e3a\u0e47-\u0e4e]')
_RANGE = re.compile(r'(?:ราคา\s*[:：]?\s*)?\d{2,3}\s*[-−–—/]\s*\d{2,3}')
_DECORATION = ' \t🚀⛔🛑🔴❌‼️▪️•✨⭐🔥'


def _announcement(text):
    """Read the admin's camp / range pairs. Never interpret the range as an amount."""
    names = {}
    previous = ''
    for raw in text.splitlines():
        line = re.sub(r'[\u200b\u200c\u200d\ufeff]', '', raw).strip(_DECORATION)
        if not line:
            continue
        if not _RANGE.fullmatch(line.translate(PLAY_COMMAND_TRANSLATION)):
            previous = line
            continue
        name = re.sub(r'^ค่าย(?:\s*[:：]\s*|\s+)', '', previous).strip(_DECORATION)
        previous = ''
        if (not 1 <= len(name) <= 100 or not any(c.isalpha() for c in name)
                or name.startswith(('ระบุชื่อ','กรุณาระบุ','เปิดจับคู่','ปิดจับคู่')) or parse_offer(name)
                or _read_offer(name,[])):
            return []
        name = _safe(name)
        names.setdefault(_norm(name),name)
    return list(names.values())


def _offer_parts(text):
    """A camp can precede the offer, follow it, or appear between side and amount."""
    compact = compact_play_command_text(text)
    for i in range(1,len(compact)):
        if compact[i-1].isdigit() and not compact[i].isdigit():
            yield compact[:i], compact[i:]
        if not compact[i].isdigit() or not compact[i-1].isdigit():
            yield compact[i:], compact[:i]
    amount = re.search(r'\d+(?:ชตย)?$',compact)
    if amount:
        left, right = compact[:amount.start()],compact[amount.start():]
        for i in range(1,len(left)):
            yield left[:i]+right, left[i:]


def find_camp_in_text(text, camps):
    # A complete bare offer has no camp keyword. Do not steal part of its alias.
    if parse_offer(text):
        return (text,camps[0],[]) if len(camps)==1 else None
    prefixes = [(name,_norm(name),_THAI_MARKS.sub('',_norm(name))) for name in camps]
    hits = {}
    for raw, keyword in _offer_parts(text):
        token = _norm(keyword)
        folded = _THAI_MARKS.sub('',token)
        if not folded or not any(c.isalpha() for c in folded):
            continue
        candidates = [(name,full,plain) for name,full,plain in prefixes if folded in plain]
        if not candidates or not parse_offer(raw):
            continue
        for name,full,plain in candidates:
            # Prefer a full spelling. Never decide between equal partial hits by list order.
            score = (2 if token==full else 1 if folded==plain else 0,len(folded),len(token))
            if name not in hits or score>hits[name][0]:
                hits[name] = score, raw, keyword
    if not hits:
        return None
    best = max(hit[0] for hit in hits.values())
    names = [name for name,hit in hits.items() if hit[0]==best]
    _, raw, keyword = hits[names[0]]
    if len(names)>1:
        if any(hits[name][1]!=raw for name in names):
            return None  # The underlying offers disagree too. Never guess a side or amount.
        return raw, keyword, names
    return raw, names[0], []


def _apply_announcement(db,room,active,uid,mid,stamp,names):
    # Only a bot admin's ordinary list can start tracking. Subsequent announcements
    # never redirect a group's confirmed pairs to a different recipient.
    if active and stamp < active['opened']:
        return
    if not db.execute("INSERT OR IGNORE INTO mx_commands VALUES (?,?)",(room,mid)).rowcount:
        return
    last = db.execute('SELECT stamp FROM mx_lists WHERE room=?',(room,)).fetchone()
    if last and stamp < last[0]:
        return
    db.execute('INSERT OR REPLACE INTO mx_lists VALUES (?,?)',(room,stamp))
    db.execute("""INSERT INTO mx_rooms(room,owner,opened,camps) VALUES (?,?,?,?)
                  ON CONFLICT(room) DO UPDATE SET camps=excluded.camps""",
               (room,uid,stamp,json.dumps(names,ensure_ascii=False)))
    # Previously confirmed rows stay intact. Retire only open posts for removed camps.
    known = {_norm(name) for name in names}
    old = db.execute("""SELECT p.mid,p.camp,c.names FROM mx_nodes p
                        LEFT JOIN mx_candidates c ON c.room=p.room AND c.mid=p.mid
                        WHERE p.room=? AND p.state='post'""",(room,)).fetchall()
    retired = []
    for row in old:
        candidates = json.loads(row['names']) if row['names'] else [row['camp']]
        if not all(_norm(n) in known for n in candidates):
            retired.append((room,row['mid']))
    db.executemany("UPDATE mx_nodes SET state='done' WHERE room=? AND mid=?",retired)


def _read_offer(text, camps):
    text = text.strip()
    choices = []
    if camps:
        pair = find_camp_in_text(text,camps)
        if pair:
            choices.append(pair)
    else:
        if parse_offer(text):
            return None
        # Open mode. Require a camp so a reply can never land on a guessed table.
        for m in reversed(list(re.finditer(r'\s+', text))):
            a, b = text[:m.start()], text[m.end():]
            choices.extend(((a, b, []), (b, a, [])))
    for raw, camp, alternatives in choices:
        if not _norm(camp) or len(camp) > 100 or not raw.strip() or not _safe(camp):
            continue
        parsed = parse_offer(raw)
        if not parsed or not 0 < parsed['amount'] <= 9007199254740991:
            continue
        token = compact_play_command_text(raw)
        # Keep price modifiers as posted. Replace only the final amount on a partial match.
        m = re.fullmatch(r'(.*?\D)\d+(ชตย)?', token)
        if not m:
            continue
        label = m.group(1) + ' {}' + (' ชตย' if m.group(2) else '')
        return _safe(camp), label, parsed['maker_side'], parsed['amount'], alternatives
    return None


def _player(db, uid):
    row = db.execute("SELECT display_name FROM line_users WHERE uid=?", (uid,)).fetchone()
    name = _safe(row[0] or '') if row else ''
    return name or 'สมาชิก ' + hashlib.sha256(uid.encode()).hexdigest()[:6]


def _row(db, room, mid):
    return db.execute('SELECT * FROM mx_nodes WHERE room=? AND mid=?', (room,mid)).fetchone()


def _resolve(db, room, owner, child, parent):
    """A reply may only progress the matching branch of the exact quoted message."""
    uid, mid, amount = child['sender'], child['mid'], child['amount']
    post = parent if parent['state']=='post' else _row(db,room,parent['post'])
    if not post or post['state']!='post' or child['stamp'] < parent['stamp']:
        return
    pid = post['mid']
    maker = post['sender']
    if parent['state']=='post':
        if uid == maker or (amount and amount > post['amount']):
            return
        old = db.execute("""SELECT * FROM mx_nodes WHERE room=? AND post=? AND sender=?
                            AND state IN ('take','counter')""", (room,pid,uid)).fetchone()
        if old and old['stamp'] > child['stamp']:
            return
        if old:
            db.execute("UPDATE mx_nodes SET state='done' WHERE room=? AND mid=?", (room,old['mid']))
        db.execute("UPDATE mx_nodes SET state='take',post=?,amount=? WHERE room=? AND mid=?",
                   (pid,amount or post['amount'],room,mid))
        return
    if parent['state']=='take':
        if uid != maker or (amount and amount > post['amount']):
            return
        take = parent
        if amount is not None:
            db.execute("UPDATE mx_nodes SET state='done' WHERE room=? AND mid=?", (room,take['mid']))
            # A counter is owned by its taker for pending lookup, even though A wrote it.
            db.execute("UPDATE mx_nodes SET state='counter',post=?,sender=?,name=? WHERE room=? AND mid=?",
                       (pid,take['sender'],take['name'],room,mid))
            return
    elif parent['state']=='counter' and uid==parent['sender']:
        take = parent
    else:
        return
    amount = take['amount']
    a,b = post['name'],take['name']
    if _norm(a)==_norm(b):
        a += ' · '+hashlib.sha256(maker.encode()).hexdigest()[:6]
        b += ' · '+hashlib.sha256(take['sender'].encode()).hexdigest()[:6]
    if post['side']!='ชนะ':
        a,b = b,a
    price = post['label'].format(amount) + ' ' + post['camp']
    payload = dict(camp=post['camp'],chaser=a,holder=b,price=price,amount=amount)
    event = hashlib.sha256((room+'|'+mid).encode()).hexdigest()
    choices = db.execute("SELECT names FROM mx_candidates WHERE room=? AND mid=?",(room,pid)).fetchone()
    if choices:
        payload.update(choices=json.loads(choices[0]),play=post['label'].format(amount))
        db.execute("INSERT INTO mx_review(owner,event,payload) VALUES(?,?,?)",
                   (owner,event,json.dumps(payload,ensure_ascii=False)))
    else:
        db.execute('INSERT INTO mx_queue(owner,event,payload) VALUES(?,?,?)',
                   (owner,event,json.dumps(payload,ensure_ascii=False)))
    db.execute("UPDATE mx_nodes SET state='done' WHERE room=? AND mid IN (?,?)",
               (room,take['mid'],mid))


def _record(db, room, active, uid, mid, stamp, text, parent, confirm):
    if _row(db,room,mid) or stamp < active['opened']:
        return
    if confirm:
        # Drop unrelated quoted confirmations once the delivery ordering window has passed.
        db.execute("DELETE FROM mx_nodes WHERE room=? AND state='waiting' AND stamp<?",
                   (room,stamp-300000))
        amount = confirm['amount']
        if amount is not None and amount > 9007199254740991:
            return
        db.execute("""INSERT INTO mx_nodes(room,mid,sender,name,stamp,parent,state,amount)
                      VALUES (?,?,?,?,?,?,'waiting',?)""",
                   (room,mid,uid,_player(db,uid),stamp,parent,amount))
    else:
        offer = _read_offer(text,json.loads(active['camps']))
        if not offer:
            return
        db.execute("""INSERT INTO mx_nodes(room,mid,sender,name,stamp,state,camp,label,side,amount)
                      VALUES (?,?,?,?,?,'post',?,?,?,?)""",
                   (room,mid,uid,_player(db,uid),stamp,*offer[:4]))
        if offer[4]:
            db.execute("INSERT INTO mx_candidates VALUES(?,?,?)",
                       (room,mid,json.dumps(offer[4],ensure_ascii=False)))
    # Concurrent webhook deliveries can reach SQLite out of order (e.g. a profile lookup).
    # Drain the small reply tree only once its parent exists.
    pending = [parent if confirm else mid]
    while pending:
        key = pending.pop()
        root = _row(db,room,key)
        if not root or root['state'] not in ('post','take','counter'):
            continue
        children = db.execute("""SELECT * FROM mx_nodes WHERE room=? AND parent=? AND state='waiting'
                                 ORDER BY stamp,rowid""", (room,key)).fetchall()
        for child in children:
            db.execute("UPDATE mx_nodes SET state='done' WHERE room=? AND mid=?", (room,child['mid']))
            _resolve(db,room,active['owner'],child,root)
            pending.append(child['mid'])
            if root['state']!='post':
                root = _row(db,room,key)
                if root['state']=='done':
                    break


    return True


def _close_room(db,room,stamp):
    db.execute('DELETE FROM mx_nodes WHERE room=?',(room,))
    db.execute('DELETE FROM mx_candidates WHERE room=?',(room,))
    db.execute('DELETE FROM mx_rooms WHERE room=?',(room,))
    db.execute('INSERT OR REPLACE INTO mx_lists VALUES (?,?)',(room,stamp))


def _control(db, room, active, uid, mid, stamp, command):
    if not db.execute('INSERT OR IGNORE INTO mx_commands VALUES (?,?)', (room,mid)).rowcount:
        return None
    if active and active['owner']!=uid:
        return
    if command=='ปิดจับคู่':
        _close_room(db,room,stamp)
        return
    camp = _safe(command.removeprefix('เปิดจับคู่').strip())
    names = json.loads(active['camps']) if active else []
    if not camp:
        names = []
    elif not any(_norm(n)==_norm(camp) for n in names):
        names.append(camp)
    db.execute("""INSERT INTO mx_rooms(room,owner,opened,camps) VALUES (?,?,?,?)
                  ON CONFLICT(room) DO UPDATE SET camps=excluded.camps""",
               (room,uid,stamp,json.dumps(names,ensure_ascii=False)))



def _private(db, uid, text, issue):
    if text=='ปิดจับคู่':
        rooms = db.execute("SELECT room FROM mx_rooms WHERE owner=?",(uid,)).fetchall()
        for row in rooms:
            _close_room(db,row[0],int(time.time()*1000))
        return 'หยุดจับคู่ในกลุ่มของคุณแล้ว ประกาศรายชื่อค่ายครั้งถัดไปจะเริ่มรอบใหม่'
    if text=='ยกเลิกเชื่อมเว็บ':
        db.execute("DELETE FROM history_access WHERE uid=? AND (purpose='mx-login' OR purpose LIKE 'mx-session:%')",(uid,))
        return 'ยกเลิกการเชื่อมเว็บแล้ว'
    base = os.environ.get('PUBLIC_BASE_URL','').rstrip('/')
    if not base and os.environ.get('RAILWAY_PUBLIC_DOMAIN'):
        base = 'https://'+os.environ['RAILWAY_PUBLIC_DOMAIN']
    if not _valid_origin(base):
        return 'ตั้ง PUBLIC_BASE_URL ใน Railway เป็นที่อยู่ HTTPS ของบอทก่อน'
    key = issue(db,uid,'mx-login',300)
    if text in ('เปิดเว็บ','เว็บกรอกแผล'):
        return 'เปิดเว็บกรอกแผลของคุณภายใน 5 นาที ลิงก์ใช้ได้ครั้งเดียว กรุณาเก็บไว้ส่วนตัว\n'+base+'/table/login#access='+key
    return 'LINE1.'+base64.urlsafe_b64encode((base+'|'+key).encode()).decode().rstrip('=')


def handle(event,text,admin,get_db,issue,reply):
    source = event.get('source') or {}
    uid = source.get('userId')
    room = source.get('groupId') or source.get('roomId')
    if not uid:
        return False
    if text in ('เปิดเว็บ','เว็บกรอกแผล','เชื่อมเว็บ','ยกเลิกเชื่อมเว็บ') or (not room and text=='ปิดจับคู่'):
        if admin and not room and source.get('type')=='user':
            with closing(get_db()) as db,db:
                db.execute('BEGIN IMMEDIATE')
                result = _private(db,uid,text,issue)
            reply(result)
        return True
    msg = event.get('message') or {}
    mid = msg.get('id')
    if not room or not mid:
        return False
    announcement = _announcement(text) if admin and '\n' in text and len(text)<=5000 else []
    if not announcement and (len(text)>240 or '\n' in text):
        return False
    cmd = None
    if admin and not announcement:
        if text=='ปิดจับคู่' or re.fullmatch(r'เปิดจับคู่(?:\s+.+)?',text):
            cmd = text
        elif text.startswith('เปิด '):
            parsed = parse_open_command(text)
            if parsed:
                cmd = 'เปิดจับคู่ '+parsed[0]
    parent = msg.get('quotedMessageId')
    confirm = parse_confirm_command(text) if parent else None
    if not cmd and not confirm and not re.search(r'\d',text):
        return False
    stamp = int(event.get('timestamp') or time.time()*1000)
    with closing(get_db()) as db,db:
        if not cmd and not announcement and not db.execute("SELECT 1 FROM mx_rooms WHERE room=?",(room,)).fetchone():
            return False
        db.execute('BEGIN IMMEDIATE')
        active = db.execute('SELECT * FROM mx_rooms WHERE room=?',(room,)).fetchone()
        if cmd:
            _control(db,room,active,uid,mid,stamp,cmd)
            return True
        if announcement:
            if active or len(announcement)>1 or '⛔' in text or '🚀' in text:
                _apply_announcement(db,room,active,uid,mid,stamp,announcement)
                return True
            return False
        if active:
            return bool(_record(db,room,active,uid,mid,stamp,text,parent,confirm))
    return False


def _valid_origin(value):
    return bool(re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::\d{1,5})?|http://(?:localhost|127\.0\.0\.1):\d{1,5}',value))


_LOGIN_HTML = r'''<!doctype html>
<html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>เปิดตารางแอดมิน</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:radial-gradient(ellipse at 10% 0,#225443,transparent 60%),#082820;font:16px/1.7 Tahoma,sans-serif;color:#183e34}
main{width:min(100%,420px);background:#fff;border-radius:24px;padding:32px;box-shadow:0 14px 70px #021b1580}h1{font-size:25px;margin:14px 0 0}p{margin:6px 0 18px}
span{font-size:13px;font-weight:bold;background:#e8f6ef;color:#126344;border-radius:10px;padding:7px 12px}b{color:#057347}
input,button{font:inherit;width:100%;padding:12px;border:1px solid #bdd3cc;border-radius:10px}
button{background:#126344;color:white;font-weight:bold;cursor:pointer;margin-top:10px}button:disabled{opacity:.6}summary{cursor:pointer;font-size:14px;color:#356653;margin-bottom:10px}#error{color:#a63220;font-size:14px}
</style></head><body><main><span>เถ้าแก่น้อย · สำหรับแอดมิน</span>
<h1>เว็บกรอกแผล</h1><p id="state">พิมพ์ <b>เปิดเว็บ</b> ในแชทส่วนตัวกับบอท แล้วเปิดลิงก์ที่ได้รับภายใน 5 นาที</p>
<div id="error" role="alert"></div>
<details id="manual"><summary>ใช้รหัสจากคำสั่ง เชื่อมเว็บ</summary>
<form id="entry"><input id="key" type="password" placeholder="วางรหัส LINE1. …" autocomplete="off" aria-label="รหัสเชื่อมเว็บ" required>
<button id="submit">เข้าสู่ตาราง</button></form></details></main>
<script>
(()=>{
const $=id=>document.getElementById(id);
const access=new URLSearchParams(location.hash.slice(1)).get('access');
if(location.hash)history.replaceState(null,'',location.pathname);
async function login(key) {
    $('submit').disabled=true;
    $('error').textContent='';
    try {
        if(!/^[A-Za-z0-9_-]{43}$/.test(key||'')) throw Error('invalid');
        const res=await fetch('/table/login',{method:'POST',credentials:'same-origin',cache:'no-store',
            headers:{'Content-Type':'application/json'},body:JSON.stringify({key})});
        if(!res.ok) throw Error(res.status===401?'invalid':'network');
        location.replace('/table');
    }catch(e){
        $('state').textContent='ขอลิงก์ใหม่โดยพิมพ์ เปิดเว็บ ในแชทส่วนตัวกับบอท';
        $('error').textContent=e.message==='invalid'?'ลิงก์หรือรหัสไม่ถูกต้อง หมดอายุ หรือถูกใช้แล้ว':'เชื่อมต่อไม่ได้ ลองเปิดลิงก์จากบอทอีกครั้ง';
        $('submit').disabled=false;
    }
}
$('entry').onsubmit=e=>{
    e.preventDefault();
    let token='';
    try{
        const code=$('key').value.trim();
        if(code.startsWith('LINE1.')){
            const parts=atob(code.slice(6).replace(/-/g,'+').replace(/_/g,'/')).split('|');
            if(parts[0]===location.origin) token=parts[1];
        }
    }catch{}
    $('key').value='';
    login(token);
};
if(access){$('state').textContent='กำลังเปิดตารางของคุณ…';login(access);}
})();
</script></body></html>
'''


def install(app,get_db,issue,lookup):
    # The existing Railway service serves the admin table and authenticates it separately
    # from both the public score page and the web editor.
    cookie_name = 'line_table_admin'
    session_kind = 'mx-session:internal'

    def public_origin():
        url = os.getenv('PUBLIC_BASE_URL','').rstrip('/')
        domain = os.getenv('RAILWAY_PUBLIC_DOMAIN','')
        return url or ('https://'+domain if domain else '')

    def scope(uid):
        return hashlib.sha256(('line-table:'+uid).encode()).hexdigest()[:32]

    def page(body):
        response = app.response_class(body,content_type='text/html; charset=utf-8')
        response.headers.update({'Cache-Control':'private, no-store','Referrer-Policy':'no-referrer',
                                 'X-Frame-Options':'DENY','X-Content-Type-Options':'nosniff'})
        return response

    @app.route('/table/login',methods=['GET','POST'])
    def table_login():
        if request.method=='GET':
            return page(_LOGIN_HTML)
        if (not _valid_origin(public_origin()) or request.headers.get('Origin')!=public_origin()
                or request.mimetype!='application/json' or (request.content_length or 0)>4096):
            return '',403
        data = request.get_json(silent=True)
        if not isinstance(data,dict):
            return '',400
        with closing(get_db()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            uid = lookup(db,data.get('key'),'mx-login')
            if not uid:
                return '',401
            db.execute("DELETE FROM history_access WHERE uid=? AND (purpose='mx-login' OR purpose LIKE 'mx-session:%')",(uid,))
            token = issue(db,uid,session_kind,43200)
        response = jsonify(ok=True)
        response.headers['Cache-Control']='no-store'
        response.set_cookie(cookie_name,token,httponly=True,secure=public_origin().startswith('https://'),
                            max_age=43200,path='/table',samesite='Strict')
        return response

    @app.get('/table')
    def table_workspace():
        with closing(get_db()) as db:
            uid = lookup(db,request.cookies.get(cookie_name),session_kind)
        if not uid:
            return page(_LOGIN_HTML)
        with app.open_resource('table.html','rb') as source:
            html=source.read().decode('utf-8')
        return page(html.replace('__MX_STORE__',scope(uid)))


    @app.post('/table/feed')
    def table_feed():
        return match_table(internal=True)

    @app.route('/match-table',methods=['POST','OPTIONS'],provide_automatic_options=False)
    def match_table(internal=False):
        origin = request.headers.get('Origin','')
        allowed = os.environ.get('MATCH_WEB_ORIGIN','').strip().rstrip('/')
        if internal:
            allowed = public_origin()
        if not _valid_origin(origin) or (allowed and allowed != origin):
            return '',403

        def respond(status=200,**body):
            res = jsonify(body)
            res.status_code = status
            res.headers.update({'Cache-Control':'no-store','Vary':'Origin',
                                'Access-Control-Allow-Origin':origin,
                                'Access-Control-Allow-Methods':'POST, OPTIONS',
                                'Access-Control-Allow-Headers':'Authorization, Content-Type',
                                'Access-Control-Max-Age':'600'})
            return res

        if request.method=='OPTIONS':
            return respond(204)
        if request.mimetype!='application/json' or (request.content_length or 0)>8192:
            return respond(400)
        auth = request.headers.get('Authorization','')
        if internal:
            key = request.cookies.get(cookie_name)
        else:
            if not auth.startswith('Bearer '):
                return respond(401)
            key = auth[7:]
        data = request.get_json(silent=True)
        if not isinstance(data,dict):
            return respond(400)
        action = data.get('action')
        if action not in ('connect','read','disconnect','choose'):
            return respond(400)
        with closing(get_db()) as db,db:
            if internal and action=='connect':
                return respond(400)
            purpose = session_kind if internal else 'mx-session:'+origin
            if action=='connect':
                db.execute('BEGIN IMMEDIATE')
                uid = lookup(db,key,'mx-login')
                if not uid:
                    return respond(401)
                db.execute("DELETE FROM history_access WHERE uid=? AND purpose='mx-login'",(uid,))
                db.execute("DELETE FROM history_access WHERE uid=? AND purpose LIKE 'mx-session:%'",(uid,))
                return respond(token=issue(db,uid,purpose,43200))
            ack = data.get('ack',[])
            if not isinstance(ack,list) or len(ack)>50 or not all(type(i) is int and 0<i<2**63 for i in ack):
                return respond(400)
            if ack or action in ('disconnect','choose'):
                db.execute('BEGIN IMMEDIATE')
            uid = lookup(db,key,purpose)
            if not uid or (internal and request.headers.get('X-Table-Scope')!=scope(uid)):
                return respond(401)
            if action=='disconnect':
                db.execute("DELETE FROM history_access WHERE uid=? AND purpose=?",(uid,purpose))
                response = respond()
                if internal:
                    response.delete_cookie(cookie_name,path='/table')
                return response
            if action=='choose':
                event, name = data.get('id'), data.get('camp')
                if not isinstance(event,str) or not isinstance(name,str):
                    return respond(400)
                found = db.execute("SELECT payload FROM mx_review WHERE owner=? AND event=?",(uid,event)).fetchone()
                if not found:
                    return respond(404)
                row = json.loads(found[0])
                if name not in row.pop('choices'):
                    return respond(400)
                row.update(camp=name,price=row.pop('play')+' '+name)
                db.execute("INSERT INTO mx_queue(owner,event,payload) VALUES(?,?,?)",
                           (uid,event,json.dumps(row,ensure_ascii=False)))
                db.execute("DELETE FROM mx_review WHERE owner=? AND event=?",(uid,event))
                return respond()
            if ack:
                db.executemany('DELETE FROM mx_queue WHERE owner=? AND seq=?',[(uid,i) for i in ack])
            rows = db.execute('SELECT * FROM mx_queue WHERE owner=? ORDER BY seq LIMIT 50',(uid,)).fetchall()
            count = db.execute('SELECT COUNT(*) FROM mx_rooms WHERE owner=?',(uid,)).fetchone()[0]
            waiting = db.execute('SELECT event,payload FROM mx_review WHERE owner=? ORDER BY rowid LIMIT 1',
                                 (uid,)).fetchone()
            review = dict(id=waiting[0],**json.loads(waiting[1])) if waiting else None
            return respond(rooms=count,review=review,rows=[dict(seq=r['seq'],id=r['event'],**json.loads(r['payload'])) for r in rows])

