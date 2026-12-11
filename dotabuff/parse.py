"""HTML -> structured data parsers for Dotabuff pages."""

import re

from bs4 import BeautifulSoup

WIN_CLASS = {"rWon": "win", "rLost": "loss"}


def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)) if el else ""


def page_access(html: str) -> str:
    """Why a player page shows what it shows: 'private' (the profile hides
    its matches), 'signed-in' (the session cookie was accepted) or
    'signed-out'. An empty match list means "end of history" only on a
    signed-in page; signed out, Dotabuff withholds the list."""
    if 'title="This profile is private"' in html:
        return "private"
    if re.search(r'data-user-id="\d+"', html):
        return "signed-in"
    return "signed-out"


def parse_player_overview(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    def _int(text: str | None) -> int | None:
        """Dotabuff formats counts with thousands separators ("3,468")."""
        if not text:
            return None
        t = text.strip().replace(",", "")
        return int(t) if t.isdigit() else None

    name = ""
    if h1 := soup.select_one(".header-content-title h1"):
        name = h1.find(text=re.compile(r"\S"), recursive=False) or _text(h1).replace("Overview", "").strip()
    if small := h1.select_one("small") if h1 else None:
        _ = small  # keep name free of the "Overview" suffix
    avatar = (soup.select_one(".header-content-secondary, .player-header") or soup)
    img = soup.select_one("img[src*='avatars']")
    avatar_url = img["src"] if img else None

    data = {
        "name": name,
        "avatar_url": avatar_url,
        "aliases": [],
        "stats": [],
        "last_match": None,
    }

    sec = soup.select_one(".header-content-secondary")
    if sec:
        for dl in sec.select("dl"):
            dd, dt = dl.find("dd"), dl.find("dt")
            label = _text(dt)
            value = _text(dd)
            if label == "Record":
                # dotabuff renders the record as spans with thousands
                # separators: wins - losses - abandons ("3,468 - 3,410 - 62")
                wr = dd.select_one(".game-record") if dd else None
                if wr:
                    def _num(sel):
                        el = wr.select_one(sel)
                        return int(el.get_text(strip=True).replace(",", "")) if el else None
                    data["wins"], data["losses"], data["abandons"] = _num(".wins"), None, None
                    data["wins"] = _num(".wins")
                    data["losses"] = _num(".losses")
                    data["abandons"] = _num(".abandons")
                else:
                    m = re.search(r"([\d,]+)\s*-\s*([\d,]+)", value)
                    if m:
                        data["wins"] = int(m.group(1).replace(",", ""))
                        data["losses"] = int(m.group(2).replace(",", ""))
            elif label == "Win Rate":
                m = re.search(r"([\d.]+)%", value)
                if m:
                    data["win_rate"] = float(m.group(1))
            elif label == "Last Match":
                t = dd.find("time", attrs={"datetime": True}) if dd else None
                data["last_match"] = t["datetime"] if t else value
            elif label == "Game Level":
                m = re.search(r"(\d+)", value)
                if m:
                    data["game_level"] = int(m.group(1))
        if rank := sec.select_one(".rank-tier-wrapper"):
            data["rank"] = rank.get("title", "").replace("Rank: ", "")

    # aliases table
    alias_rows = []
    for table in soup.find_all("table"):
        txt = _text(table)
        m = re.match(r"Aliases (.*)", txt)
        if m:
            for row in table.select("tbody tr"):
                cells = [_text(td) for td in row.select("td")]
                if len(cells) >= 2:
                    alias_rows.append({"alias": cells[0], "last_used": cells[1]})
            break
    data["aliases"] = alias_rows

    # stats tables: "Lifetime Stats" with multiple thead/tbody groups
    # (Overview, Lobby Type, Game Mode, Faction, Region)
    cats = {"Lobby Type": "lobby", "Game Mode": "mode", "Faction": "faction", "Region": "region"}
    for table in soup.find_all("table"):
        txt = _text(table)
        if not txt.startswith("Overview Matches Win Rate Stats"):
            continue
        current = None
        for group in table.find_all(["thead", "tbody"]):
            for tr in group.select("tr"):
                tds = tr.select("td")
                if group.name == "thead":
                    header = _text(tr.select_one("th"))
                    current = cats.get(header, header.lower().replace(" ", "_"))
                elif len(tds) == 3:
                    label, matches, rate = [_text(td) for td in tds]
                    m = re.search(r"([\d.]+)%", rate)
                    if label.startswith("Stats Recorded"):
                        data["stats_recorded"] = _int(matches)
                        continue
                    data["stats"].append({
                        "category": current,
                        "label": label,
                        "matches": _int(matches),
                        "win_rate": float(m.group(1)) if m else None,
                    })
        break
    return data


def parse_matches_page(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    # the player's matches table is the one whose links point at /matches/<id>
    table = None
    for t in soup.find_all("table"):
        if t.select_one("a[href*='/matches/']"):
            table = t
            break
    result: dict = {"matches": [], "next_page": None}

    # pagination
    pager = soup.select_one(".pager, .pagination, nav.pagination")
    if pager:
        nxt = pager.find("a", string=re.compile("Next"))
        if nxt and nxt.get("href"):
            m = re.search(r"[?&]page=(\d+)", nxt["href"])
            result["next_page"] = int(m.group(1)) if m else True

    if table is None:
        return result

    # column map from thead (expand colspan so empty th cells keep an index)
    col = {}
    idx = 0
    for th in table.select("thead th"):
        name = _text(th).strip().lower()
        span = int(th.get("colspan", 1))
        if name:
            col[name] = idx
        idx += span

    for tr in table.select("tbody tr"):
        tds = tr.select("td")
        if len(tds) < 5:
            continue
        match = {}

        hero_td = tds[col.get("hero", 1)]
        hero_a = tr.select_one("td.cell-large a[href*='/matches/']") or hero_td.select_one("a[href*='/heroes/']")
        if not hero_a:
            continue
        match["hero"] = _text(hero_a)
        if img := hero_td.select_one("img[src*='/heroes/']"):
            if m := re.search(r"/heroes/([\w-]+)\.(jpg|png)", img.get("src", "")):
                match["hero_slug"] = m.group(1)
        for a in tr.select("a[href*='/matches/']"):
            if m := re.search(r"/matches/(\d+)", a.get("href", "")):
                match["match_id"] = int(m.group(1))
                break
        hero_cell = tr.select_one("td.cell-large")
        sub = _text(hero_cell.select_one("div.subtext") or "").split("x5")[0].strip() if hero_cell else ""
        if sub:
            match["rank_at_match"] = sub

        # result + date live in the same cell
        result_td = tds[col["result"]] if "result" in col else None
        if result_td is not None:
            won = result_td.select_one("a.won, a.lost, .won, .lost")
            classes = "".join(won.get("class", [])) if won else ""
            match["result"] = "win" if "won" in classes else ("loss" if "lost" in classes else None)
            t = result_td.find("time", attrs={"datetime": True})
            match["date"] = t["datetime"] if t else None

        if "type" in col:
            td = tds[col["type"]]
            tip = td.select_one("span[rel='tooltip']")
            # lobby = text node before the party icon; mode = subtext line
            lobby_text = ""
            for child in td.contents:
                if isinstance(child, str) and child.strip():
                    lobby_text = child.strip()
                    break
            match["lobby"] = lobby_text
            if tip:
                match["party"] = tip.get("title")
                small = tip.select_one("small.subtitle")
                if small and (m := re.search(r"x(\d+)", _text(small))):
                    match["party_size"] = int(m.group(1))
            subtext = td.select_one("div.subtext")
            match["mode"] = _text(subtext) if subtext else None

        if "duration" in col:
            match["duration"] = _text(tds[col["duration"]]).strip()

        if "kda" in col:
            vals = [ _text(s) for s in tds[col["kda"]].select(".kda-record .value") ]
            if len(vals) == 3:
                match["kills"], match["deaths"], match["assists"] = map(int, vals)

        if "items" in col:
            items = []
            for a in tds[col["items"]].select("a[href*='/items/']"):
                img = a.find("img")
                slug = a["href"].split("/items/")[-1]
                name = (img.get("alt") if img else None) or slug
                # purchase time is the next overlay div (e.g. "15m")
                tdiv = a.find_next("div", class_=re.compile("tw-absolute"))
                it = {"slug": slug, "item": name}
                if tdiv and (tm := re.match(r"^(\d+m|\d+s|\d+h\d*m?)$", _text(tdiv))):
                    it["bought_at"] = tm.group(1)
                items.append(it)
            match["items"] = items

        result["matches"].append(match)
    return result


def parse_match_page(html: str) -> dict:
    """Parse a dotabuff /matches/<id> page: meta + both team rosters."""
    soup = BeautifulSoup(html, "html.parser")
    out: dict = {"players": []}

    # --- meta from the header info (dl/dt/dd pairs) ---
    meta_text = _text(soup)
    m = re.search(r"(\w+ Victory|Radiant Victory|Dire Victory)", meta_text)
    if m:
        out["winner"] = m.group(1)
    header = soup.select_one(".match-header, header")
    for dl in soup.select("dl"):
        dt, dd = dl.find("dt"), dl.find("dd")
        if not dt:
            continue
        label = _text(dt)
        value = _text(dd)
        if label == "Lobby Type":
            out["lobby"] = value
        elif label == "Game Mode":
            out["mode"] = value
        elif label == "Region":
            out["region"] = value
        elif label == "Duration":
            out["duration"] = value
        elif label == "Radiant" or label == "Dire":
            continue
    if t := soup.select_one(".match-header time[datetime], time[datetime]"):
        out["date"] = t.get("datetime")

    # --- team rosters ---
    for table in soup.select("table.match-team-table"):
        team = None
        # team name is the nearest preceding h2/header text
        prev = table.find_previous(string=re.compile(r"(Radiant|Dire)"))
        if prev:
            team = _text(prev.find_parent(["h2", "header", "th"]) or prev)[:20]
        slot_idx = 0
        for tr in table.select("tbody tr"):
            classes = " ".join(tr.get("class", []))
            if "col-hints" in classes and "faction-" not in classes:
                continue
            pm = re.search(r"player-(\d+)", classes)
            faction = "radiant" if "faction-radiant" in classes else ("dire" if "faction-dire" in classes else None)
            if faction is None:
                continue
            hero_img = tr.select_one("td img[src*='/assets/heroes/']")
            if not hero_img:
                continue
            p = {
                "team": team or faction,
                "faction": faction,
                "slot_index": slot_idx,
                "account_id": int(pm.group(1)) if pm else None,
                "anonymous": pm is None,
                "hero": hero_img.get("alt"),
                "name": None,
            }
            name_a = tr.select_one("a.link-type-player")
            if name_a and "players" in (name_a.get("href") or ""):
                p["name"] = _text(name_a)
                if p["account_id"] is None:
                    pm2 = re.search(r"/players/(\d+)", name_a["href"])
                    if pm2:
                        p["account_id"] = int(pm2.group(1))
                        p["anonymous"] = False
            # level badge overlay in hero cell (a pure-number overlay div)
            for badge in tr.select("td div.tw-absolute"):
                lm = re.fullmatch(r"\d+", _text(badge))
                if lm:
                    p["level"] = int(lm.group(0))
                    break

            # stats by header acronym titles (skip r-tab-button header rows)
            heads = [th.get("title") or _text(th) for th in table.select("thead tr:not(.r-tab-buttons) th")]
            tds = tr.select("td")
            if len(heads) == len(tds):
                # abandoned badge lives in the player cell's subtext
                # (<div class="subtext abandoned">Abandoned</div>)
                p["abandoned"] = tr.select_one("td .subtext.abandoned") is not None
                for name, td in zip(heads, tds):
                    if name in ("K", "Kills"):
                        p["kills"] = _text(td)
                    elif name in ("D", "Deaths"):
                        p["deaths"] = _text(td)
                    elif name in ("A", "Assists"):
                        p["assists"] = _text(td)
                    elif name in ("NET", "Net Worth", "NW"):
                        p["net_worth"] = _text(td)
                    elif name in ("LH", "Last Hits"):
                        p["last_hits"] = _text(td)
                    elif name in ("DN", "Denies"):
                        p["denies"] = _text(td)
                    elif name == "GPM":
                        p["gpm"] = _text(td)
                    elif name == "XPM":
                        p["xpm"] = _text(td)
                    elif name == "Items":
                        # 2026 markup nests the neutral inside
                        # player-active-items as .player-neutral-item
                        containers = td.select(
                            ".player-active-items, .player-backpack-items, "
                            ".player-neutral-items, .player-stash-items, .player-neutral-item"
                        )
                        items = []
                        for c in containers:
                            kind = "active" if "player-active" in " ".join(c.get("class", [])) else \
                                   "neutral" if "neutral" in " ".join(c.get("class", [])) else \
                                   "backpack" if "backpack" in " ".join(c.get("class", [])) else "other"
                            links = c.select("a[href*='/items/']")
                            if kind == "active":
                                # the neutral container nests inside the active
                                # container — don't double-count its link
                                links = [a for a in links if not a.find_parent(class_="player-neutral-item")]
                            for a in links:
                                img = a.find("img")
                                items.append({
                                    "slug": a["href"].split("/items/")[-1],
                                    "item": (img.get("alt") if img else None) or a["href"].split("/items/")[-1],
                                    "slot": kind,
                                })
                        p["items"] = items
                        p["treads"] = sum(1 for i in items if i["slug"] == "power-treads")
            out["players"].append(p)
            slot_idx += 1
    return out


def parse_records_page(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for article in soup.select("article"):
        h = article.select_one("header h2, header")
        table = article.select_one("table")
        if not table:
            continue
        records = []
        for tr in table.select("tbody tr"):
            tds = [_text(td) for td in tr.select("td")]
            if len(tds) >= 2:
                records.append(tds)
        out.append({"section": _text(h), "records": records})
    return {"sections": out}
