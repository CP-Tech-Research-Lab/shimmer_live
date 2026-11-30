"""The order of your Shimmers: the start page lists them in it (within each group) and checks them in it.

Stored in the config as a list of Bluetooth addresses, first = highest priority, so it survives restarts.
Dragging a row in the table moves that Shimmer; using Shimmers (live data, SD recording) moves them to the top,
so the ones in use come first. Shimmers not in the list yet (just paired) come after the listed ones, by name.
"""
KEY = "priority"


def _stored(cfg) -> list:
    return [m for m in cfg.data.get(KEY, []) if isinstance(m, str)]


def order(cfg, macs, names=None) -> list:
    """These addresses in priority order. names: {mac: name}, to sort the ones not ranked yet."""
    rank = {m: i for i, m in enumerate(_stored(cfg))}
    names = names or {}
    return sorted(macs, key=lambda m: (rank.get(m, len(rank)), (names.get(m) or m).lower()))


def _save(cfg, ranked):
    seen, out = set(), []
    for m in ranked:
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    cfg.data[KEY] = out
    cfg.save()


def move(cfg, shown, mac, target, after=False) -> None:
    """Drag and drop: put `mac` just before (or after) `target`. shown: the addresses as the table lists them now,
    so Shimmers never ranked before get the place they are shown in."""
    current = order(cfg, shown)
    if mac not in current or target not in current or mac == target:
        return
    current.remove(mac)
    current.insert(current.index(target) + (1 if after else 0), mac)
    _save(cfg, current + [m for m in _stored(cfg) if m not in current])


def promote(cfg, macs) -> None:
    """These Shimmers were just used: to the top, keeping their order among themselves."""
    macs = [m for m in macs if m]
    if macs:
        _save(cfg, macs + [m for m in _stored(cfg) if m not in macs])


def rotation(ordered, last) -> list:
    """The checking order for this round: `ordered` (priority order), starting just after `last`, the one checked
    last in the previous round, and wrapping round. So each round carries on down the list instead of starting
    at the top again (a round has time for only a few Shimmers that are switched off: ~5 s each), and every
    Shimmer gets its turn. last None or unknown: from the top."""
    if last not in ordered:
        return list(ordered)
    i = ordered.index(last) + 1
    return ordered[i:] + ordered[:i]
