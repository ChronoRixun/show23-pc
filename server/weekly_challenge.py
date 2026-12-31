"""Challenge of the Week from this server: one matchup of our own per calendar week, and the player's own best.

One batter against one pitcher of the computer until nine strikes. The game asks for the week's challenge
(challenge.current), sends its numbers after every strike (challenge.post_stats) and shows two lists
(challenge.view_leaderboard and leaderboard.view_challenge). Nothing here needs the internet, and nothing is
sent anywhere: the only name in the lists is the player's own.

The matchups are in content/<title>/weekly/challenges.json. They name players by their number in the disc
roster. A number the roster doesn't have gives no error in the game, just another player, so a matchup whose
players are missing or in the wrong role is passed over for the next one.

The best rounds are kept in the progress file, under "weekly_challenge": {"weeks": {"<year><week>": {"best",
"open", "tries"}}}. An open round is one that was left; the game goes on with it and counts a strike for it.
Ported from Show 24 at 7e51d7b. Show 23 readers: 0xaf67e0, 0x1d3ce65 and 0xe700d5.
"""
import datetime
import io
import json
import xml.etree.ElementTree as ET

FIRST_MONDAY = datetime.date(2026, 12, 28)      # the week of the first matchup in the list
KEPT_WEEKS = 60
# During a round the game shows this row under the player's running score (0xafa617), so the name says what it is.
BEST_NAME = 'Your best'
STRIKES = 9
NUMBERS = ('points', 'hits', 'pitches', 'longest_hit', 'strikes', 'high_momentum', 'streak', 'perfect_perfects',
           'perfect_streak', 'high_points', 'home_runs')
LIMIT = 2**31 - 1
RESULTS = {'Put In Play', 'Weak Hit', 'Line Drive', 'Deep Fly', 'Home Run', 'Ball', 'Foul', 'Miss', 'Strike', 'Pitches',
           'Distance', 'Hit LF', 'Hit CF', 'Hit RF'}      # any other word makes a bonus unreachable (0xaf803e)
TIMES = (1305, 1905)                            # the game turns everything else into 1305
# The page draws the name column between rank and points.
COLUMNS = (('rank', 'RANK'), ('points', 'POINTS'), ('hits', 'HITS'))


def check(entry):
    """Why a matchup of the content file can't be used, or None. The game copies a bonus name as a format string
    into 64 bytes (0x1aae9a1), so it is short and has no percent sign."""
    def text(value, most):
        return isinstance(value, str) and value.strip() == value and 0 < len(value.encode()) <= most and '%' not in value

    def number(value, low, high):
        return type(value) is int and low <= value <= high
    if not isinstance(entry, dict):
        return 'not an object'
    if not (number(entry.get('batter'), 1, 65535) and number(entry.get('pitcher'), 1, 65535)):
        return 'batter or pitcher'
    if not number(entry.get('stadium'), 0, 29) or entry.get('time') not in TIMES or not number(entry.get('clouds'), 0, 3):
        return 'park, time or clouds'
    if entry.get('text') == '[[TEXT]]' or not text(entry.get('text'), 160):
        return 'text'
    bonuses = entry.get('bonuses')
    if not isinstance(bonuses, list) or len(bonuses) != 4:
        return 'four bonuses are needed'
    for bonus in bonuses:
        if not isinstance(bonus, dict) or not text(bonus.get('name'), 30) or not text(bonus.get('text'), 60):
            return 'bonus text'
        if bonus.get('within') not in ('Strike', 'Out', 'Session') or not number(bonus.get('points'), 1, 10000) or not number(bonus.get('multiplier'), 0, 10):
            return 'bonus value'
        hits = bonus.get('hits')
        if not isinstance(hits, dict) or not 1 <= len(hits) <= 10 or not all(k in RESULTS and number(v, 1, 1000) for k, v in hits.items()):
            return 'bonus results'
    return None


def read_content(path, log=print):
    """The usable matchups of the content file. A bad one is left out and named, a bad file gives none."""
    try:
        with open(path, encoding='utf-8') as file:
            entries = json.load(file)['challenges']
        good = []
        for index, entry in enumerate(entries):
            why = check(entry)
            if why:
                log(f'weekly challenge: matchup {index + 1} is left out ({why})')
            else:
                good.append(entry)
        return good
    except (OSError, ValueError, KeyError, TypeError) as error:
        log(f'weekly challenge: no matchups ({type(error).__name__})')
        return []


def monday(day):
    return day - datetime.timedelta(days=day.weekday())


def week_number(day):
    """The challenge's id in the game: year and calendar week, so it's never 0 and never comes twice."""
    year, week, _ = day.isocalendar()
    return year * 100 + week


def matchup(entries, day, players):
    """This week's matchup with its two players, or None. `players` is {roster number: card} of the loaded disc roster."""
    start = (monday(day) - FIRST_MONDAY).days // 7
    for step in range(len(entries)):
        entry = entries[(start + step) % len(entries)]
        batter, pitcher = players.get(entry['batter']), players.get(entry['pitcher'])
        if (batter and pitcher and batter.get('is_hitter') is True and pitcher.get('is_hitter') is False
                and batter.get('team_id') in range(30) and pitcher.get('team_id') in range(30)):
            return entry, batter, pitcher
    return None


def weeks_of(state):
    """The kept weeks of the progress, repaired in place where they can't be read."""
    kept = state.get('weekly_challenge')
    if not isinstance(kept, dict) or not isinstance(kept.get('weeks'), dict):
        kept = state['weekly_challenge'] = {'weeks': {}}
    return kept['weeks']


def round_of(value):
    if not isinstance(value, dict) or not all(type(value.get(key)) is int and 0 <= value[key] <= LIMIT for key in NUMBERS):
        return None
    return {key: value[key] for key in NUMBERS}


def week_of(state, number):
    """A copy of one week: {"best": round or None, "open": round or None, "tries": number}."""
    week = weeks_of(state).get(str(number))
    week = week if isinstance(week, dict) else {}
    tries = week.get('tries')
    return dict(best=round_of(week.get('best')), open=round_of(week.get('open')),
                tries=tries if type(tries) is int and 0 <= tries <= LIMIT else 0)


def parse_upload(raw):
    """A duplicated field has no unambiguous value. Reject it before looking at saved progress."""
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError('repeated field')
        return data

    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError, RecursionError):
        return None


def take_upload(state, day, batter, params):
    """One challenge.post_stats into the progress. Returns what it was, or None if it doesn't belong to a known week.

    Only a finished round can become the best. The first upload of a round has no strikes and starts a new try; a
    round that goes on comes with one strike more. The game sends the end of a round twice."""
    if not isinstance(params, dict) or type(params.get('is_complete')) is not bool:
        return None
    number, roster = params.get('id'), params.get('roster_id')
    now = round_of(params)
    if type(number) is not int or type(roster) is not int or not now:
        return None
    if not 1 <= number <= LIMIT or not 1 <= roster <= 65535:
        return None
    if now['strikes'] > STRIKES or params['is_complete'] != (now['strikes'] == STRIKES):
        return None
    if now['home_runs'] > now['hits'] or now['hits'] > now['pitches'] or now['high_points'] > now['points']:
        return None
    if now['pitches'] == 0 and any(value for key, value in now.items() if key != 'strikes'):
        return None

    kept = state.get('weekly_challenge')
    weeks = kept.get('weeks') if isinstance(kept, dict) else None
    old = weeks.get(str(number)) if isinstance(weeks, dict) else None
    if number != week_number(day) and not isinstance(old, dict):
        return None
    if number == week_number(day) and roster != batter:
        return None
    if isinstance(old, dict) and roster != old.get('batter'):
        return None
    week = week_of(state, number)
    week['batter'] = roster
    if params['is_complete']:
        if not week['open'] and not week['best']:
            return None
        if week['open'] and any(now[key] < week['open'][key] for key in ('points', 'hits', 'pitches', 'longest_hit')):
            return None
        # The last update can include points that were still counting up on the first one.
        def score(result):
            return result['points'], result['longest_hit'], result['hits']

        better = not week['best'] or score(now) > score(week['best'])
        if not week['open'] and not better:
            return 'the same end again'
        week['open'] = None
        if better:
            week['best'] = now
        what = 'finished, the best so far' if better else 'finished'
    else:
        fresh = not week['open'] or (now['strikes'] == 0 and now['pitches'] == 0 and week['open']['pitches'] > 0)
        if fresh:
            week['tries'] = min(week['tries'] + 1, LIMIT)
        elif any(now[key] < week['open'][key] for key in ('points', 'hits', 'pitches', 'strikes')):
            return None
        week['open'] = now
        what = 'started' if fresh else 'going on'
    weeks = weeks_of(state)
    weeks[str(number)] = week
    # The local clock can move back before every saved week.
    older = sorted(key for key in weeks if len(key) == 6 and key.isdecimal() and key != str(week_number(day)))
    for old in older[:max(0, len(weeks) - KEPT_WEEKS)]:
        del weeks[old]
    return what


def last_name(card):
    first, _, last = card['name'].strip().partition(' ')
    return (last or first).strip().upper()


def picture_name(day):
    """The box's texture; a name of its own each week, so the game never shows a picture it kept from another one."""
    return f'WEEKLY_MATCHUP_{week_number(day)}'


def element(parent, tag, /, **values):
    """A child element; the game wants "true" and "false" and leaves out nothing it knows."""
    def text(value):
        return 'true' if value is True else 'false' if value is False else str(value)
    return ET.SubElement(parent, tag, {key: text(value) for key, value in values.items()})


def text_of(root):
    return ET.tostring(root, encoding='unicode')


def own_row(user, week, *, rank=None, pitches=True):
    row = {'username': user, 'attempts': week['tries']}
    row.update({name: value for name, value in week['best'].items() if name != 'strikes' and (pitches or name != 'pitches')})
    if rank is not None:
        row['rank'] = rank
    return row


def ratings(batter, pitcher):
    """The three numbers under each name: the players' ratings from the roster, not season statistics."""
    side = 'left' if pitcher.get('throw_hand') == 'L' else 'right'
    return ((('OVR', pitcher.get('ovr')), ('K/9', pitcher.get('k_per_bf')), ('BB/9', pitcher.get('bb_per_bf'))),
            (('OVR', batter.get('ovr')), ('CON', batter.get(f'contact_{side}')), ('POW', batter.get(f'power_{side}'))))


def current(state, day, chosen, picture=''):
    """The answer to challenge.current. Without a picture the box stays dark, as it is without the attribute."""
    entry, batter, pitcher = chosen
    number = week_number(day)
    week = week_of(state, number)
    root = ET.Element('response')
    challenge = element(root, 'challenge', id=number, attendance='1.0', description=entry['text'], stadium_id=entry['stadium'],
                        time_of_day=entry['time'], cloud_cover=entry['clouds'])
    if picture:
        challenge.set('matchup_info_texture', picture)
    home = batter.get('team_id') == entry['stadium']
    thrown, hit = ratings(batter, pitcher)
    for name, card, at_home, numbers in (('pitcher', pitcher, not home, thrown), ('batter', batter, home, hit)):
        player = element(challenge, name, mlb_player_id=card['roster_player_id'], team_id=card['team_id'], is_home=at_home)
        stat = element(player, 'stat')
        for label, value in numbers:
            if value is not None:
                element(stat, 'PlayerStat', name=label, value=value)
    parlays = element(challenge, 'parlays')
    for bonus in entry['bonuses']:
        parlay = element(parlays, 'parlay', name=bonus['name'], description=bonus['text'], time_criteria=bonus['within'],
                         points=bonus['points'], momentum=bonus['multiplier'])
        criterias = element(parlay, 'hit_criterias')
        for result, count in bonus['hits'].items():
            element(criterias, 'hit_criteria', count=count, result=result)
    if week['open'] is not None and week['open']['strikes'] < STRIKES:
        element(challenge, 'in_progress', challenge_id=number, **week['open'])
    first = monday(day)
    lists = element(element(challenge, 'leaderboard_lists'), 'individual_list')
    element(lists, 'item', start_date=first.strftime('%m/%d/%Y'), end_date=(first + datetime.timedelta(days=6)).strftime('%m/%d/%Y'),
            is_current='Y', offset=0)
    top = element(challenge, 'leaderboard_top_ten')
    if week['best'] is not None and week['best']['points']:     # else the intro names a leader with 0 points
        element(top, 'challenger', level=1, **own_row(BEST_NAME, week, rank=1, pitches=False))
    return text_of(root)


def board(state, day, user):
    """The answer to challenge.view_leaderboard: the list after a round."""
    week = week_of(state, week_number(day))
    root = ET.Element('response')
    rows = element(root, 'leaderboard')
    element(root, 'leaderboard_columns')
    if week['best'] is not None:
        element(rows, 'player', **own_row(BEST_NAME, week, rank=1))
        element(root, 'my_stats', **own_row(user, week, rank=1, pitches=False))
    else:
        element(root, 'my_stats')
    return text_of(root)


def page(state, day, user, account):
    """The answer to leaderboard.view_challenge: the page behind "Leaderboard" in front of the challenge.

    The same page and form as the Diamond Dynasty event standings. The reader wants all three children, also when
    they are empty (0xe700d5), and takes the counts from the leaderboard element (0xe70200)."""
    week = week_of(state, week_number(day))
    there = week['best'] is not None
    root = ET.Element('response')
    rows = element(root, 'leaderboard', total=int(there), page=1, total_pages=1, total_challenges=1)
    columns, mine = element(root, 'leaderboard_columns'), element(root, 'my_stats')
    for name, label in COLUMNS:
        element(columns, 'column', name=name, display_name=label)
    if there:
        row = own_row(user, week, rank=1)
        element(rows, 'player', player_id=account, platform='PS4', platform_id=account, platform_acct_id=account, **row)
        mine.attrib.update({name: str(value) for name, value in row.items()})      # the line under the list
    return text_of(root)


def document(title, entry):
    """The answer to document.view_by_title in the category COTW: the two text pages of the challenge."""
    if title == 'Challenge of the Week Rules and Policy':
        heading, parts = 'Rules', (
            f'One batter, one pitcher^n^You bat until you have {STRIKES} strikes. Three strikes are an out.',
            'Points^n^Hits score points. The Multiplier in the bar at the top is applied to them.',
            "This week's bonuses^n^" + '^n^'.join(f"{b['name']}: {b['text']} ({b['points']} points)" for b in entry['bonuses']),
            'Tries^n^Play as often as you like. Only your best finished round of the week counts. '
            'The leaderboard inside a round is brought up to date when you leave the challenge.',
            'Leaving a round^n^You can leave in the middle and go on later. That costs one strike.',
            'A new matchup every Monday^n^The leaderboard is your own: scores stay on this PC. There are no prizes.')
    elif title == 'Challenge of the Week Tips':
        heading, parts = 'Gameplay Tips', (
            'Read the bonuses first^n^They are different every week, and one of them may fit the way you hit.',
            'Wait for your pitch^n^Only strikes end the round. A pitch outside the zone costs you nothing if you let it go.',
            'Build up the Multiplier^n^Every ball you let go raises it. An out sets it back to 1.',
            'Show Hits^n^After a round, Show Hits draws every ball you hit in that round.')
    else:
        return None
    root = ET.Element('response')
    element(root, 'document', title=heading).text = '^n^^n^'.join(parts)
    return text_of(root)


# Show 24 box layout, drawn locally on the installed banner. The Show 23 crop needs a live check.
ITALIC_FACES = ('segoeuii.ttf', 'calibrii.ttf', 'ariali.ttf', 'DejaVuSans-Oblique.ttf',
                'LiberationSans-Italic.ttf')
BOLD_ITALIC_FACES = ('seguisbi.ttf', 'arialbi.ttf', 'DejaVuSans-BoldOblique.ttf', 'LiberationSans-BoldItalic.ttf')
UPRIGHT_FACES = ('segoeui.ttf', 'arial.ttf', 'DejaVuSans.ttf', 'LiberationSans-Regular.ttf')


def _font(faces, size):
    from PIL import ImageFont
    for face in faces:
        try:
            return ImageFont.truetype(face, size)
        except OSError:
            continue
    return None


def _fitted(draw, text, faces, width, max_size):
    for size in range(max_size, 13, -1):
        font = _font(faces, size)
        if font is None:
            return None
        left, _, right, _ = draw.textbbox((0, 0), text, font=font)
        if right - left <= width:
            return font
    return font


MATCHUP_BOX = (372, 325, 1673, 892)


def render_matchup(source, pitcher, batter, bonuses):
    """The Challenge of the Week's box: both last names and the bonus tasks [(name, points)] on the disc's own
    picture of a pitcher (left) and a batter (right)."""
    try:
        from PIL import Image, ImageDraw
        left, top, right, bottom = MATCHUP_BOX
        width, height, bleed = right - left, bottom - top, 24       # a little more on each side than is shown
        with Image.open(source) as picture:
            art = picture.convert('RGB')
        shown = round(art.width * height / width)
        box = art.crop((0, 20, art.width, 20 + shown)).resize((width + 2 * bleed, height + 2 * bleed), Image.Resampling.LANCZOS).convert('RGBA')
        layer = Image.new('RGBA', box.size)
        draw = ImageDraw.Draw(layer)
        dark = bleed + round(height * .53)
        for y in range(dark, layer.height):
            draw.line((0, y, layer.width, y), fill=(8, 11, 25, min(225, (y - dark) * 2)))
        faces, plain = BOLD_ITALIC_FACES + ITALIC_FACES + UPRIGHT_FACES, UPRIGHT_FACES + ITALIC_FACES

        def write(x, y, text, faces, size, room, anchor, fill='white'):
            font = _fitted(draw, text, faces, room, size)
            if font is None:
                raise OSError('no font')
            x, y = bleed + round(x), bleed + round(y * height)
            draw.text((x + 2, y + 3), text, font=font, anchor=anchor, fill=(0, 0, 0, 200))
            draw.text((x, y), text, font=font, anchor=anchor, fill=fill)
        write(44, .68, pitcher, faces, 68, 520, 'ls')
        write(width - 44, .68, batter, faces, 68, 520, 'rs')
        write(width / 2, .68, 'VS', faces, 52, 110, 'ms', (255, 200, 40))
        for index, (name, points) in enumerate(bonuses):
            x, room = width * (index + .5) / len(bonuses), width // len(bonuses) - 20
            write(x, .82, name, faces, 33, room, 'ms')
            write(x, .9, f'{points} points', plain, 28, room, 'ms', (255, 214, 90))
        box.alpha_composite(layer)
        whole = Image.new('RGB', (2048, 1024), (8, 11, 25))
        whole.paste(box.convert('RGB'), (left - bleed, top - bleed))
        out = io.BytesIO()
        whole.save(out, 'WEBP', quality=90, method=4)
        return out.getvalue()
    except Exception:
        return None
