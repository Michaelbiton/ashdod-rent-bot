"""Find the same apartment posted on another source (or reposted on the same one)."""
import re
from difflib import SequenceMatcher
from statistics import median

from .models import Listing

TEXT_SIMILARITY = 0.8   # same post pasted into several groups, with small edits


def _close_price(a: int | None, b: int | None, tolerance=0.05) -> bool:
    return a is not None and b is not None and abs(a - b) <= tolerance * max(a, b)


def _norm_text(s: str | None) -> str:
    return re.sub(r"[^\w]+", " ", s or "").strip().lower()


def similar_text(a: str | None, b: str | None) -> bool:
    ta, tb = _norm_text(a)[:600], _norm_text(b)[:600]  # the opening is enough, and keeps regroup fast
    if len(ta) < 40 or len(tb) < 40:
        return False
    m = SequenceMatcher(None, ta, tb, autojunk=False)
    return m.quick_ratio() >= TEXT_SIMILARITY and m.ratio() >= TEXT_SIMILARITY


_STREET_WORDS = {"רחוב", "רח", "שד", "שדרות", "שדרת", "דרך"}


def _street_key(s: str) -> str:
    """'שד' הרצל' / 'שדרות הרצל' -> 'הרצל'; word order ignored ('המלך חזקיה' = 'חזקיה המלך')."""
    words = re.sub(r"[^\w\s]", " ", s).split()
    return " ".join(sorted(w for w in words if w not in _STREET_WORDS))


def same_street(a: str, b: str) -> bool:
    ka, kb = _street_key(a), _street_key(b)
    wa, wb = set(ka.split()), set(kb.split())
    if wa and wb and (wa <= wb or wb <= wa):  # 'בית רוגוזין' (Komo) vs 'רוגוזין' (Yad2)
        return True
    return ka == kb or SequenceMatcher(None, ka, kb).ratio() >= 0.8  # 'מיימון' vs 'מימון'


def conflict(a: Listing, b: Listing) -> bool:
    """Facts known on both sides that disagree: such listings are never one apartment."""
    return bool(
        (a.neighborhood and b.neighborhood and a.neighborhood != b.neighborhood)
        or (a.street and b.street and not same_street(a.street, b.street))
        or (a.house_number and b.house_number and a.house_number != b.house_number)
        # two flats in one building; agents reuse one text and one phone for a whole project
        or (a.floor is not None and b.floor is not None and a.floor != b.floor)
    )


def same_apartment(a: Listing, b: Listing) -> bool:
    if a.source == b.source and a.source_id == b.source_id:
        return True
    if conflict(a, b) or not _close_price(a.price, b.price):
        return False
    # Strong signs win even when the room counts differ: owners often type 3 in one ad and 4.5 in another.
    if a.phone and a.phone == b.phone:
        return True
    if similar_text(a.description, b.description):
        return True
    if (a.street and b.street and a.house_number and a.house_number == b.house_number
            and a.floor is not None and a.floor == b.floor and a.price == b.price):
        return True
    if a.rooms is not None and b.rooms is not None and a.rooms != b.rooms:
        return False
    # Same neighborhood, rooms, exact price and floor: almost always one apartment posted twice.
    if (a.neighborhood and a.rooms is not None and a.price == b.price
            and a.floor is not None and a.floor == b.floor):
        return True
    if not (a.street and b.street):
        return False
    # Same street and price: also need the house number, or the same floor when one side has no number.
    if a.house_number and b.house_number:
        return a.house_number == b.house_number
    return a.floor is not None and a.floor == b.floor


def find_group(listing: Listing, recent: list[Listing]) -> int | None:
    for other in recent:
        if other.group_id and same_apartment(listing, other):
            return other.group_id
    return None


def regroup(listings: list[Listing]) -> dict[int, int]:
    """Work out the groups of stored listings again with the current rules.

    Merges duplicates that were missed and splits groups that held two apartments. A group id is the id
    of its first listing, so a new group keeps an existing id only if that listing is in it (alerts stay
    attached); otherwise it takes the id of its own oldest listing.
    Returns {listing_id: new_group_id} for the listings whose group changes.
    """
    items = sorted({l.id: l for l in listings if l.id and l.group_id}.values(), key=lambda l: l.id)  # oldest first
    parent = {l.id: l.id for l in items}
    comp = {l.id: [l] for l in items}  # members of each root, to refuse a merge that a chain would force

    def root(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, a in enumerate(items):
        for b in items[i + 1:]:
            ra, rb = root(a.id), root(b.id)
            if ra == rb or not same_apartment(a, b):
                continue
            # A post with no street can match two listings on different streets; never join those through it.
            if any(conflict(x, y) for x in comp[ra] for y in comp[rb]):
                continue
            keep, drop = min(ra, rb), max(ra, rb)
            parent[drop] = keep
            comp[keep] += comp.pop(drop)

    changes = {}
    for members in comp.values():
        ids = {l.id for l in members}
        anchored = [l.group_id for l in members if l.group_id in ids]  # groups whose first listing is here
        group = min(anchored) if anchored else min(ids)
        changes.update({l.id: group for l in members if l.group_id != group})
    return changes


def median_price(listing: Listing, recent: list[Listing]) -> tuple[int, str] | None:
    """Median rent of similar listings: same neighborhood first, else all of Ashdod."""
    if listing.rooms is None:
        return None
    similar = [o for o in recent if o.price and o.rooms is not None and abs(o.rooms - listing.rooms) <= 0.5]
    local = [o.price for o in similar if listing.neighborhood and o.neighborhood == listing.neighborhood]
    if len(local) >= 5:
        return int(median(local)), listing.neighborhood
    city = [o.price for o in similar]
    if len(city) >= 5:
        return int(median(city)), "אשדוד"
    return None
