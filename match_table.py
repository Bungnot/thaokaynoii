"""LINE reply matching for the existing table. No wallet, settlement or player notifications."""
import base64
import secrets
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
        """CREATE TABLE IF NOT EXISTS mx_board (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,
            body TEXT NOT NULL)""",
        """INSERT OR IGNORE INTO mx_board VALUES(1,0,'{"tables":[],"history":[],"fees":[]}')""",
        """CREATE TABLE IF NOT EXISTS mx_rooms (
           room TEXT PRIMARY KEY, owner TEXT NOT NULL, opened INTEGER NOT NULL,
           camps TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS mx_candidates (
           room TEXT, mid TEXT, names TEXT NOT NULL, PRIMARY KEY(room,mid))""",
        """CREATE TABLE IF NOT EXISTS mx_review (
           event TEXT PRIMARY KEY, owner TEXT NOT NULL, payload TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS mx_review_owner ON mx_review(owner)",
        """CREATE TABLE IF NOT EXISTS mx_rounds (
           room TEXT NOT NULL, camp_key TEXT NOT NULL, day INTEGER NOT NULL,
           number INTEGER NOT NULL, PRIMARY KEY(room,camp_key))""",
        """CREATE TABLE IF NOT EXISTS mx_camp_since (
           room TEXT PRIMARY KEY, starts TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS mx_lists (
           room TEXT PRIMARY KEY, stamp INTEGER NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS mx_admin_exemptions (
           uid TEXT PRIMARY KEY, excluded INTEGER NOT NULL CHECK(excluded IN (0,1)),
           changed_by TEXT NOT NULL, stamp INTEGER NOT NULL)""",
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
    _init_round_marks(db)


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
_RANGE = re.compile(r'(?:ราคา\s*[:：]?\s*)?\d{2,3}(?:\s*[-−–—/]\s*\d{2,3})?')
_DECORATION = ' \t🚀⛔🛑🔴❌‼️▪️•✨⭐🔥'


def _announcement(text):
    """Read the admin's camp / range pairs. Never interpret the range as an amount."""
    names = {}
    previous = ''
    marked = any(c in text for c in '⛔🚀🛑🔴')
    for raw in text.splitlines():
        line = re.sub(r'[\u200b\u200c\u200d\ufeff]', '', raw).strip(_DECORATION)
        if not line:
            continue
        price = line.translate(PLAY_COMMAND_TRANSLATION)
        if not _RANGE.fullmatch(price) or (not marked and not re.search(r'[-/]',price)):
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


def _round_title(name, number):
    return name if number <= 1 else f'{name}({number})'


def _round_day(stamp):
    return (stamp + 7 * 3600 * 1000) // 86400000


def _round_parts(title):
    key = _norm(title)
    suffix = re.search(r'\(([1-9]\d{0,8})\)$', key)
    if suffix and int(suffix[1]) >= 2:
        return key[:suffix.start()], int(suffix[1])
    return key, 1


def _init_round_marks(db):
    # Existing installations already have mx_rounds. Keep their current number and all rows.
    cols = {r[1] for r in db.execute('PRAGMA table_info(mx_rounds)')}
    for field in ('last_peh', 'started'):
        if field not in cols:
            db.execute(f'ALTER TABLE mx_rounds ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0')
    db.execute("""CREATE TABLE IF NOT EXISTS mx_peh_marks (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL, name TEXT NOT NULL,
        recorded TEXT NOT NULL, UNIQUE(room,name))""")
    # Only the existing authenticated, deduplicated เปะ handler inserts into peh_history.
    # Keep the latest marker independently of subsequent public history edits and deletes.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='mx_peh_added'").fetchone():
        db.execute("""INSERT OR IGNORE INTO mx_peh_marks(room,name,recorded)
                      SELECT room,name,max(recorded) FROM peh_history
                      WHERE recorded >= date('now','+7 hours') GROUP BY room,name""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS mx_peh_added AFTER INSERT ON peh_history
            BEGIN
                INSERT OR REPLACE INTO mx_peh_marks(room,name,recorded)
                SELECT NEW.room, NEW.name, NEW.recorded
                WHERE NOT EXISTS (SELECT 1 FROM mx_peh_marks
                    WHERE room=NEW.room AND name=NEW.name AND recorded>NEW.recorded);
            END""")


def _peh_marks(db,room,stamp):
    from datetime import datetime
    marks = {}
    for row in db.execute('SELECT seq,name,recorded FROM mx_peh_marks WHERE room=?',(room,)):
        try:
            when = round(datetime.fromisoformat(row['recorded']).timestamp()*1000)
        except (ValueError,OverflowError,OSError):
            continue
        if when > stamp or _round_day(when) != _round_day(stamp):
            continue
        name = re.sub(r'^ค่าย(?:\s*[:：]\s*|\s+)', '', row['name'].strip(_DECORATION))
        key = _round_parts(_safe(name))[0]
        marks[key] = max(marks.get(key,(0,0)), (when,row['seq']))
    return marks


def _opened_rounds(db):
    opened = {}
    def reserve(name):
        key,number = _round_parts(name)
        opened.setdefault(key,set()).add(number)
    for t in json.loads(_board_row(db)['body'])['tables']:
        reserve(t['title'])
    for row in db.execute('SELECT payload FROM mx_queue'):
        reserve(json.loads(row[0])['camp'])
    for row in db.execute('SELECT payload FROM mx_review'):
        for title in json.loads(row[0])['choices']:
            reserve(title)
    return opened


def _assign_rounds(db, room, active, stamp, names, starts):
    """Only a new เปะ followed by an announcement of that camp advances the round."""
    day = _round_day(stamp)
    prior = {r['camp_key']: r for r in db.execute('SELECT * FROM mx_rounds WHERE room=?',(room,))}
    marks = _peh_marks(db,room,stamp)
    opened = _opened_rounds(db)
    changed = set()
    for name in names:
        k = _norm(name)
        old = prior.get(k)
        occupied = opened.get(k,set())
        same_day = old and old['day']==day
        number = old['number'] if same_day else max(occupied,default=1)
        started = (old['started'] or starts.get(k,0)) if same_day else 0
        last = old['last_peh'] if same_day else 0
        # An administrator may have consolidated old duplicate tables before the first peh.
        if not last and occupied and number not in occupied:
            number = max(occupied)
        when,seq = marks.get(k,(0,0))
        if old and old['day'] != day:
            changed.add(k)
        if seq > last and when >= started:
            # Several peh lines for one listing still end just that one round.
            number += 1
            while number in occupied:
                number += 1
            last,started = seq,stamp
            changed.add(k)
        db.execute("""INSERT INTO mx_rounds(room,camp_key,day,number,last_peh,started)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(room,camp_key) DO UPDATE SET
                      day=excluded.day, number=excluded.number, last_peh=excluded.last_peh,
                      started=excluded.started""",(room,k,day,number,last,started or stamp))
    return changed


def _display_camp(index, name):
    return _round_title(name, index.get(_norm(name),1))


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
    # A repeated list extends the same round for retained names. A late delivery
    # must not create a post under a name that was added after that message.
    previous = db.execute("SELECT starts FROM mx_camp_since WHERE room=?",(room,)).fetchone()
    starts = json.loads(previous[0]) if previous else {}
    if active:
        for name in json.loads(active['camps']):
            starts.setdefault(_norm(name),active['opened'])
    changed = _assign_rounds(db,room,active,stamp,names,starts)
    starts = {_norm(name):stamp if _norm(name) in changed else starts.get(_norm(name),stamp) for name in names}
    db.execute("INSERT OR REPLACE INTO mx_camp_since VALUES (?,?)",(room,json.dumps(starts)))
    # Previously confirmed rows stay intact. Retire open posts for removed camps and previous rounds.
    known = {_norm(name) for name in names} - changed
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
    text = re.sub(r'(?<!\d)\d{1,3}(?:,\d{3})+(?![\d,])',lambda m:m[0].replace(',',''),text.strip())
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
    db.execute("UPDATE mx_nodes SET state='done' WHERE room=? AND mid IN (?,?)",
               (room,take['mid'],mid))
    # Consume this reply once, but leave the original offer open for other players.
    # Only the two actual participants count, not the owner of the group announcement.
    admins = {row[0] for row in db.execute(
        "SELECT uid FROM bot_admins WHERE uid IN (?,?)", (maker,take['sender']))}
    if len(admins) == 2:
        return
    if admins:
        member_uid = take['sender'] if maker in admins else maker
        if db.execute("SELECT 1 FROM mx_admin_exemptions WHERE uid=? AND excluded=1",
                      (member_uid,)).fetchone():
            return
    amount = take['amount']
    a,b = post['name'],take['name']
    if _norm(a)==_norm(b):
        a += ' · '+hashlib.sha256(maker.encode()).hexdigest()[:6]
        b += ' · '+hashlib.sha256(take['sender'].encode()).hexdigest()[:6]
    if post['side']!='ชนะ':
        a,b = b,a
    # Freeze the title before queuing, even if the dashboard is closed.
    index = dict(db.execute("SELECT camp_key,number FROM mx_rounds WHERE room=?",(room,)))
    camp = _display_camp(index,post['camp'])
    price = post['label'].format(amount) + ' ' + camp
    payload = dict(camp=camp,chaser=a,holder=b,price=price,amount=amount)
    event = hashlib.sha256((room+'|'+mid).encode()).hexdigest()
    choices = db.execute("SELECT names FROM mx_candidates WHERE room=? AND mid=?",(room,pid)).fetchone()
    if choices:
        payload.update(choices=[_display_camp(index,n) for n in json.loads(choices[0])],play=post['label'].format(amount))
        db.execute("INSERT INTO mx_review(owner,event,payload) VALUES(?,?,?)",
                   (owner,event,json.dumps(payload,ensure_ascii=False)))
    else:
        db.execute('INSERT INTO mx_queue(owner,event,payload) VALUES(?,?,?)',
                   (owner,event,json.dumps(payload,ensure_ascii=False)))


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
        latest = db.execute("SELECT stamp FROM mx_lists WHERE room=?",(room,)).fetchone()
        if latest and stamp < latest[0]:
            current = db.execute("SELECT starts FROM mx_camp_since WHERE room=?",(room,)).fetchone()
            starts = json.loads(current[0]) if current else {}
            if any(stamp < starts.get(_norm(n),active['opened']) for n in (offer[4] or [offer[0]])):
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
    db.execute('DELETE FROM mx_camp_since WHERE room=?',(room,))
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
    else:
        if not any(_norm(n)==_norm(camp) for n in names):
            names.append(camp)
        _apply_announcement(db,room,active,uid,mid,stamp,names)
        return
    db.execute("""INSERT INTO mx_rooms(room,owner,opened,camps) VALUES (?,?,?,?)
                  ON CONFLICT(room) DO UPDATE SET camps=excluded.camps""",
               (room,uid,stamp,json.dumps(names,ensure_ascii=False)))



def _private(db, uid, text, issue):
    if text=='ปิดจับคู่':
        rooms = db.execute("SELECT room FROM mx_rooms WHERE owner=?",(uid,)).fetchall()
        for row in rooms:
            _close_room(db,row[0],int(time.time()*1000))
        return 'หยุดจับคู่ในกลุ่มของคุณแล้ว ประกาศอีกครั้งเพื่อเปิดจับคู่ ค่ายที่เปะแล้วจะเริ่มรอบถัดไป'
    if text=='ยกเลิกเชื่อมเว็บ':
        db.execute("DELETE FROM history_access WHERE uid=? AND (purpose='mx-login' OR purpose LIKE 'mx-session:%')",(uid,))
        return 'ยกเลิกการเชื่อมเว็บแล้ว'
    base = os.environ.get('PUBLIC_BASE_URL','').rstrip('/')
    if not base and os.environ.get('RAILWAY_PUBLIC_DOMAIN'):
        base = 'https://'+os.environ['RAILWAY_PUBLIC_DOMAIN']
    if not _valid_origin(base):
        return 'ตั้ง PUBLIC_BASE_URL ใน Railway เป็นที่อยู่ HTTPS ของบอทก่อน'
    if text in ('เปิดเว็บ','เว็บกรอกแผล'):
        return ('ตารางร่วมของแอดมิน บันทึกที่อยู่นี้ไว้ได้เลย\n'+base+'/table\n'
                'เฉพาะครั้งแรกบนเครื่องใหม่ พิมพ์ เชื่อมเว็บ ในแชทส่วนตัวนี้เพื่อรับรหัส')
    key = issue(db,uid,'mx-login',300)
    return 'LINE1.'+base64.urlsafe_b64encode((base+'|'+key).encode()).decode().rstrip('=')


# Administrative commands require an explicit verb and one real LINE user mention.
_EXEMPT_COMMAND = re.compile(
    r'^(ยกเว้น|ไม่กรอก|เช็คยกเว้น|เช็กยกเว้น|ยกเลิกยกเว้น|เลิกยกเว้น|กรอกปกติ)(?=\s|@|$)'
)


def _mentioned_member(msg, command):
    mention = msg.get('mention')
    items = mention.get('mentionees') if isinstance(mention,dict) else None
    if not isinstance(items,list) or len(items)!=1 or not isinstance(items[0],dict):
        return None
    entry = items[0]
    uid = entry.get('userId')
    if (entry.get('type')!='user' or entry.get('isSelf') or not isinstance(uid,str)
            or not uid.strip() or len(uid)>128):
        return None
    raw = msg.get('text','')
    # Match the tagged span, not a typed name that might precede a different tag.
    before, at, rest = raw.partition('@')
    if not at or before.strip()!=command or not rest.strip():
        return None
    tag = ('@'+rest).rstrip().rstrip('\u200b\ufeff')
    # The prefix contains only Thai letters and spaces. A name can contain emoji.
    if entry.get('index',len(before)) != len(before):
        return None
    if entry.get('length',len(tag)) not in (len(tag),len(tag.encode('utf-16-le'))//2):
        return None
    return uid.strip()


def _exempt_command(db,room,mid,admin_uid,stamp,command,msg):
    if not db.execute('INSERT OR IGNORE INTO mx_commands VALUES (?,?)',(room,mid)).rowcount:
        return None
    member = _mentioned_member(msg,command)
    if not member:
        return f'พิมพ์ {command} ตามด้วย @ แล้วเลือกสมาชิก 1 คนจากรายชื่อ LINE'
    if db.execute('SELECT 1 FROM bot_admins WHERE uid=?',(member,)).fetchone():
        return 'บัญชีนี้เป็นแอดมินอยู่แล้ว ระบบจะข้ามคู่แอดมินกับแอดมินเสมอ'
    old = db.execute('SELECT excluded,stamp FROM mx_admin_exemptions WHERE uid=?',(member,)).fetchone()
    if command in ('เช็คยกเว้น','เช็กยกเว้น'):
        return ('บัญชีนี้ได้รับการยกเว้นเมื่อจับคู่กับแอดมินทุกกลุ่ม' if old and old[0]
                else 'บัญชีนี้กรอกอัตโนมัติตามปกติ')
    if old and stamp<old[1]:
        return 'มีคำสั่งใหม่กว่าแล้ว จึงคงการตั้งค่าล่าสุดไว้'
    excluded = int(command in ('ยกเว้น','ไม่กรอก'))
    # Keep a removal timestamp to prevent a delayed older add from re-enabling it.
    db.execute("""INSERT INTO mx_admin_exemptions(uid,excluded,changed_by,stamp) VALUES(?,?,?,?)
                  ON CONFLICT(uid) DO UPDATE SET excluded=excluded.excluded,
                      changed_by=excluded.changed_by,stamp=excluded.stamp""",
               (member,excluded,admin_uid,stamp))
    if excluded:
        return '✅ ยกเว้นบัญชีที่แท็กเมื่อจับคู่กับแอดมินทุกกลุ่มแล้ว คู่กับสมาชิกทั่วไปยังกรอกตามปกติ'
    return '✅ ยกเลิกการยกเว้นแล้ว คู่ใหม่ของบัญชีนี้จะกรอกตามปกติทุกกลุ่ม'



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
    manage = _EXEMPT_COMMAND.match(text)
    if manage and (len(text)==manage.end() or text[manage.end():].lstrip().startswith('@')):
        if admin:
            with closing(get_db()) as db,db:
                db.execute('BEGIN IMMEDIATE')
                result = _exempt_command(db,room,mid,uid,int(event.get('timestamp') or time.time()*1000),
                                         manage[1],msg)
            if result:
                reply(result)
        return True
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
<title>ตารางร่วม · เถ้าแก่น้อย</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:radial-gradient(ellipse at 10% 0,#225443,transparent 60%),#082820;font:16px/1.7 Tahoma,sans-serif;color:#183e34}
main{width:min(100%,420px);background:#fff;border-radius:24px;padding:32px;box-shadow:0 14px 70px #021b1580}h1{font-size:25px;margin:14px 0 0}p{margin:6px 0 18px}
span{font-size:13px;font-weight:bold;background:#e8f6ef;color:#126344;border-radius:10px;padding:7px 12px}b{color:#057347}
input,button{font:inherit;width:100%;padding:12px;border:1px solid #bdd3cc;border-radius:10px}
button{background:#126344;color:white;font-weight:bold;cursor:pointer;margin-top:10px}button:disabled{opacity:.6}summary{cursor:pointer;font-size:14px;color:#356653;margin-bottom:10px}#error{color:#a63220;font-size:14px}

body{background:radial-gradient(ellipse at 50% 5%,#e3ddff,transparent 65%),#f4f5fc;color:#212144}
main{min-width:0;box-shadow:0 18px 60px #33217518;padding:clamp(21px,6vw,34px);border:1px solid #ebe8fb}
header{display:flex;align-items:center;gap:10px;font-weight:bold;color:#5035bb}
button{background:#5438cc;border-color:#5438cc}input{border-color:#d1cdef;background:#fafaff}
b,summary{color:#5035bb}p{color:#585c79}
</style></head><body><main><header><svg width="38" height="38" viewBox="0 0 40 40" aria-hidden="true"><defs><linearGradient id="stamp" x2=".89" y2=".9"><stop stop-color="#8870ff"/><stop offset="1" stop-color="#4930c8"/></linearGradient></defs><rect x="1" y="1" width="38" height="38" rx="12" fill="url(#stamp)"/><g transform="translate(21 18) rotate(-45)"><path fill="#ffbc49" d="M-4-2.7Q-10-9-13-7l2 5v4l-2 5Q-9 9-4 3Z"/><path d="M-9-3Q3-10 13 0 3 10-9 3Z" fill="white"/><circle cx="2" r="2.7" fill="#5a41d9"/><path d="M-10-1.8q-4-1-8 2 3.6 2.6 8 1.6z" fill="#ffe474"/></g><path d="m10 8 1 3 3 1-3 1-1 3-1-3-3-1 3-1zm19 15 .9 2.6 2.5 1-2.5.8L29 30l-.9-2.6-2.5-.8 2.5-1z" fill="#fff4c8"/></svg>เถ้าแก่น้อย</header>
<h1>ตารางร่วมของแอดมิน</h1>
<p id="state">พิมพ์ <b>เชื่อมเว็บ</b> ในแชทส่วนตัวกับบอท แล้ววางรหัสที่ได้รับภายใน 5 นาที</p>
<div id="error" role="alert"></div>
<form id="entry"><input id="key" type="password" placeholder="วางรหัส LINE1. …" autocomplete="off" aria-label="รหัสเชื่อมเว็บ" required>
<button id="submit">ยืนยันเครื่องนี้และเข้าตาราง</button></form>
<p style="font-size:13px;color:#517368;margin:16px 0 0">จำเครื่องนี้ 30 วัน · ใช้ลิงก์เดิมได้ทุกครั้ง<br>ใช้เครื่องร่วมกับผู้อื่น ควรออกจากระบบเมื่อเสร็จ</p></main>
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
        $('state').textContent='พิมพ์ เชื่อมเว็บ ในแชทส่วนตัวกับบอทเพื่อรับรหัสใหม่';
        $('error').textContent=e.message==='invalid'?'ลิงก์หรือรหัสไม่ถูกต้อง หมดอายุ หรือถูกใช้แล้ว':'เชื่อมต่อไม่ได้ ลองอีกครั้ง';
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


# The board is common to registered bot admins. A queue item is retired in
# the same SQLite transaction that adds it to the board, never by an individual tab.
_DEVICE_SECONDS = 30*24*3600
_COOKIE = 'line_table_admin'
_BOARD_LIMIT = 16*1024*1024


def _board_row(db):
    return db.execute('SELECT revision,body FROM mx_board WHERE singleton=1').fetchone()


def _save_board(db, board):
    data=json.dumps(board,ensure_ascii=False,allow_nan=False,separators=(',',':'))
    db.execute('UPDATE mx_board SET revision=revision+1,body=? WHERE singleton=1',(data,))


def _collect_pairs(db):
    # Caller holds a write transaction. This also imports unacknowledged
    # deliveries left by the earlier per-device version.
    rows = db.execute('SELECT seq,event,payload FROM mx_queue ORDER BY seq LIMIT 300').fetchall()
    if not rows:
        return
    board=json.loads(_board_row(db)['body'])
    camps={}
    for table in board['tables']:
        camps.setdefault(_norm(table['title']),table)
    for queued in rows:
        item=json.loads(queued['payload'])
        key=_norm(item['camp'])
        if key not in camps:
            camps[key]={'id':secrets.token_hex(16),'title':item['camp'],'rows':[]}
            board['tables'].append(camps[key])
        records=camps[key]['rows']
        meta={'id':queued['event'],'price':item['price'],'amount':item['amount']}
        new=[item['chaser'],item['price'],item['holder'],'',0,0,meta,queued['event']]
        blank=next((i for i,r in enumerate(records) if not any(r[:7])),None)
        if blank is None:
            records.append(new)
        else:
            records[blank]=new
    _save_board(db,board)
    db.execute('DELETE FROM mx_queue WHERE seq<=?',(rows[-1]['seq'],))


def _snapshot(db):
    if db.execute('SELECT 1 FROM mx_queue LIMIT 1').fetchone():
        db.execute('BEGIN IMMEDIATE')
        _collect_pairs(db)
    return _board_row(db)


def _profit_change(board, change):
    if not isinstance(change, dict):
        raise ValueError('invalid change')
    if change == {'kind':'clearBoard'}:
        board['tables'] = []
        board['history'] = []
        return
    if change == {'kind':'clearFees'}:
        board['fees'] = []
        return
    if change.get('kind') == 'clearProfit':
        for record in board['history']:
            record['profitCleared'] = 1
        return
    if change.get('kind') != 'close' or type(change['draw']) is not bool:
        raise ValueError('invalid close')
    table = next((t for t in board['tables'] if t['id'] == change['id']), None)
    if table is None:
        raise ValueError('camp not open')
    board['tables'].remove(table)
    if change['draw']:
        if change['profit'] != 0 or change['archive'] is not None:
            raise ValueError('invalid draw')
        for row in table['rows']:
            row[3] = ''
    table.update(profit=change['profit'], timestamp=change['timestamp'], closedAtISO=change['closedAtISO'])
    board['history'].append(table)
    archive = change['archive']
    if archive is not None:
        if not isinstance(archive, dict) or archive['title'] != table['title'] or archive['closedAtISO'] != table['closedAtISO']:
            raise ValueError('invalid archive')
        board['fees'].append(archive)


def _validate_board(board):
    # Only the documented fields can be persisted. In particular no arbitrary
    # attributes may reach the original application's history/print templates.
    def check(ok):
        if not ok:
            raise ValueError('invalid board')
    def plain(s):
        return (isinstance(s,str) and len(s)<=1024 and not re.search(r'[\x00-\x1f<>]',s))
    def ident(s):
        return isinstance(s,str) and re.fullmatch(r'[a-f0-9-]{16,64}',s)
    def amount(n):
        return type(n) in (int,float) and 0<=n<10**16
    def safe_values(value):
        if isinstance(value,dict):
            for k,v in value.items():
                check(re.fullmatch(r'[A-Za-z][A-Za-z0-9]*',k) and k not in ('constructor','prototype'))
                safe_values(v)
        elif isinstance(value,list):
            for v in value:
                safe_values(v)
        elif isinstance(value,str):
            check(plain(value))
        elif value is not None:
            check(amount(value))
    check(isinstance(board,dict) and set(board)=={'tables','history','fees'})
    check(all(isinstance(x,list) for x in board.values()))
    safe_values(board)
    tids=set()
    rids=set()
    for table in board['tables']+board['history']:
        check(isinstance(table,dict) and plain(table['title']) and isinstance(table['rows'],list))
        check(ident(table['id']) and table['id'] not in tids)
        tids.add(table['id'])
        for row in table['rows']:
            check(isinstance(row,list) and len(row)==8 and all(plain(s) for s in row[:3]))
            check(row[3] in ('','C','H') and row[4] in (0,1) and row[5] in (0,1))
            check(ident(row[7]) and row[7] not in rids)
            rids.add(row[7])
            meta=row[6]
            if meta is not None:
                check(isinstance(meta,dict) and ident(meta['id']) and plain(meta['price']) and amount(meta['amount']))
    for record in board['history']:
        check(amount(record['profit']) and plain(record['timestamp']) and plain(record['closedAtISO']))
        check(not re.search(r'["\x27\x60\\]',record['timestamp']))
    for fee in board['fees']:
        check(isinstance(fee,dict) and isinstance(fee['rows'],list))
        for r in fee['rows']:
            check(isinstance(r,dict) and plain(r['name']) and amount(r['fee']) and isinstance(r['camps'],list))
            check(plain(r['monthLabel']) and re.fullmatch(r'\d{4}-\d{2}',r['monthKey']))


def install(app,get_db,issue,lookup):
    def api(status=200,**body):
        result=jsonify(body)
        result.status_code=status
        result.headers['Cache-Control']='private, no-store'
        return result

    def origin_ok():
        src=os.environ.get('PUBLIC_BASE_URL','').rstrip('/')
        if not src and os.environ.get('RAILWAY_PUBLIC_DOMAIN'):
            src='https://'+os.environ['RAILWAY_PUBLIC_DOMAIN']
        return (_valid_origin(src) and request.headers.get('Origin')==src
                and request.mimetype=='application/json')

    def page(html):
        response=app.response_class(html,content_type='text/html; charset=utf-8')
        response.headers.update({'Cache-Control':'private, no-store','Referrer-Policy':'no-referrer',
                                 'X-Frame-Options':'DENY','X-Content-Type-Options':'nosniff'})
        return response

    def session_uid(db):
        key=request.cookies.get(_COOKIE,'')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}',key):
            return None
        digest=hashlib.sha256(key.encode()).hexdigest()
        row=db.execute("""SELECT a.uid FROM history_access a JOIN bot_admins b ON a.uid=b.uid
            WHERE a.digest=? AND (a.purpose LIKE 'mx-session:device:%' OR a.purpose='mx-session:internal')
            AND a.expires>?""",(digest,int(time.time()))).fetchone()
        return row[0] if row else None

    def scope(uid):
        return hashlib.sha256(('line-table:'+uid).encode()).hexdigest()[:32]

    @app.get('/table')
    @app.get('/table/')
    def table_workspace():
        with closing(get_db()) as db,db:
            uid=session_uid(db)
            if not uid:
                return page(_LOGIN_HTML)
            snapshot=_snapshot(db)
        with app.open_resource('table.html','rb') as source:
            html=source.read().decode('utf-8')
        initial=json.dumps({'directSaves':True,'revision':snapshot['revision'],'board':json.loads(snapshot['body'])},
                           ensure_ascii=True,separators=(',',':')).replace('<',r'\u003c')
        return page(html.replace('__MX_STORE__',scope(uid)).replace('__MX_INITIAL__',initial))

    @app.route('/table/login',methods=['GET','POST'])
    def table_login():
        if request.method=='GET':
            return page(_LOGIN_HTML)
        if not origin_ok() or (request.content_length or 0)>4096:
            return api(403)
        data=request.get_json(silent=True)
        if not isinstance(data,dict):
            return api(400)
        with closing(get_db()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            uid=lookup(db,data.get('key'),'mx-login')
            if not uid:
                return api(401)
            db.execute("DELETE FROM history_access WHERE uid=? AND purpose='mx-login'",(uid,))
            token=issue(db,uid,'mx-session:device:'+secrets.token_hex(12),_DEVICE_SECONDS)
        result=api()
        result.set_cookie(_COOKIE,token,httponly=True,secure=request.headers['Origin'].startswith('https://'),
                          max_age=_DEVICE_SECONDS,path='/table',samesite='Strict')
        return result

    @app.post('/table/feed')
    def shared_feed():
        if not origin_ok():
            return api(403)
        if (request.content_length or 0)>_BOARD_LIMIT:
            return api(413)
        data=request.get_json(silent=True)
        if not isinstance(data,dict):
            return api(400)
        action=data.get('action')
        if action not in ('read','save','choose','disconnect'):
            return api(400)
        with closing(get_db()) as db,db:
            uid=session_uid(db)
            if not uid or request.headers.get('X-Table-Scope')!=scope(uid):
                return api(401)
            if action=='disconnect':
                digest=hashlib.sha256(request.cookies[_COOKIE].encode()).hexdigest()
                db.execute("DELETE FROM history_access WHERE digest=? AND uid=?",(digest,uid))
                result=api()
                result.delete_cookie(_COOKIE,path='/table')
                return result
            if action=='choose':
                event,name=data.get('id'),data.get('camp')
                if not isinstance(event,str) or not isinstance(name,str):
                    return api(400)
                db.execute('BEGIN IMMEDIATE')
                found=db.execute('SELECT owner,payload FROM mx_review WHERE event=?',(event,)).fetchone()
                if not found:
                    return api(409)
                row=json.loads(found['payload'])
                if name not in row.pop('choices'):
                    return api(400)
                row.update(camp=name,price=row.pop('play')+' '+name)
                db.execute('INSERT INTO mx_queue(owner,event,payload) VALUES(?,?,?)',
                           (found['owner'],event,json.dumps(row,ensure_ascii=False)))
                db.execute('DELETE FROM mx_review WHERE event=?',(event,))
                _collect_pairs(db)
                return api()
            rev=data.get('revision',-1)
            if type(rev) is not int:
                return api(400)
            if action=='save' and 'change' not in data:
                try:
                    _validate_board(data['board'])
                except (ValueError,TypeError,KeyError,RecursionError,OverflowError):
                    return api(422)
            if action=='save' or db.execute('SELECT 1 FROM mx_queue LIMIT 1').fetchone():
                db.execute('BEGIN IMMEDIATE')
                _collect_pairs(db)
            else:
                db.execute('BEGIN')
            actual=db.execute('SELECT revision FROM mx_board WHERE singleton=1').fetchone()[0]
            result={'revision':actual}
            if actual!=rev:
                result['board']=json.loads(_board_row(db)['body'])
            elif action=='save':
                if 'change' in data:
                    if 'board' in data:
                        return api(400)
                    board=json.loads(_board_row(db)['body'])
                    try:
                        _profit_change(board, data['change'])
                        _validate_board(board)
                    except (ValueError,TypeError,KeyError,RecursionError,OverflowError):
                        return api(422)
                else:
                    board=data['board']
                _save_board(db,board)
                result.update(revision=actual+1,saved=True)
            row=db.execute('SELECT event,payload FROM mx_review ORDER BY rowid LIMIT 1').fetchone()
            result['review']=dict(id=row[0],**json.loads(row[1])) if row else None
            result['rooms']=db.execute('SELECT count(*) FROM mx_rooms').fetchone()[0]
            return api(409 if action=='save' and actual!=rev else 200,**result)
