"""Printable agent guide: one page per agent, English and Kiswahili side by side, with the station, a QR code of the agent's
personal link, and the SMS / USSD fallbacks. Reads the links file written by `manage.py links`. The output contains every
agent's secret link: print it, then delete it.  Standard library only."""
import base64
import csv
import html
import mimetypes
import os

import core
import qr

SW_SEATS = {"president": "Rais", "governor": "Gavana", "senator": "Seneta", "woman_rep": "Mwakilishi wa Wanawake", "mp": "Mbunge", "mca": "Diwani"}

CSS = """
@page { size: A4; margin: 12mm; }
* { box-sizing: border-box; }
body { margin: 0; font: 10.5pt/1.3 system-ui, "Segoe UI", Roboto, Arial, sans-serif; color: #111; background: #fff; }
.page { page-break-after: always; break-after: page; padding: 0; height: 268mm; overflow: hidden; }
.page:last-child { page-break-after: auto; break-after: auto; }
.head { display: flex; align-items: center; gap: 12px; border-bottom: 3px solid var(--accent); padding-bottom: 6px; margin-bottom: 8px; }
.logo { width: 64px; height: 64px; background: center / contain no-repeat; flex: none; }
.head h1 { font-size: 15pt; margin: 0; } .head p { margin: 2px 0 0; color: #444; }
.who { display: flex; gap: 14px; align-items: center; background: #f3f5f8; border-radius: 8px; padding: 6px 12px; margin-bottom: 8px; }
.who .qr { flex: none; } .who .qr svg { width: 38mm; height: 38mm; display: block; }
.who h2 { margin: 0 0 4px; font-size: 14pt; } .who p { margin: 2px 0; }
.link { font: 8.5pt/1.3 ui-monospace, Consolas, monospace; word-break: break-all; color: #333; }
.secret { background: #fff3cd; border: 1px solid #e0b400; border-radius: 6px; padding: 6px 10px; margin: 0 0 10px; font-size: 10.5pt; }
table { width: 100%; border-collapse: collapse; } td { vertical-align: top; padding: 4px 8px; border-top: 1px solid #ddd; width: 50%; }
td.n { width: 1%; font-weight: 700; color: var(--accent); font-size: 13pt; padding-right: 2px; }
th { text-align: left; font-size: 10pt; text-transform: uppercase; letter-spacing: .04em; color: #555; padding: 4px 8px; }
.sw { color: #1a3d6b; } .fall { margin-top: 10px; border: 1px dashed #999; border-radius: 8px; padding: 8px 12px; }
.fall code { font: 10.5pt ui-monospace, Consolas, monospace; background: #eef; padding: 1px 4px; border-radius: 3px; }
.sample { position: fixed; top: 38%; left: 8%; font-size: 90pt; color: #d00; opacity: .12; transform: rotate(-25deg); pointer-events: none; }
"""


def _e(x):
    return html.escape(str(x or ""), quote=True)


def _logo_css(cfg):
    img = (cfg.get("app") or {}).get("logo_image") or ""
    path = os.path.join(core.HERE, "web", img.lstrip("/")) if img else ""
    if not (img and os.path.isfile(path)):
        return ""
    mime = mimetypes.guess_type(path)[0] or "image/png"
    with open(path, "rb") as f:
        return f".logo {{ background-image: url(data:{mime};base64,{base64.b64encode(f.read()).decode()}); }}"


def page(row, cfg, seats, sms_number="", ussd="", help_phone="", sample=False):
    en = " → ".join(s["short"] for s in seats)
    sw = " → ".join(SW_SEATS.get(s["code"], s["short"]) for s in seats)
    steps = [
        ("After counting each seat, photograph the signed Form 34A: phone flat above the form, good light, all four corners visible.",
         "Baada ya kuhesabu kila kiti, piga picha Fomu 34A iliyotiwa saini: simu juu ya fomu, mwanga mzuri, pembe zote nne zionekane."),
        ("Open your link (scan the QR code). Start with the President.",
         "Fungua kiungo chako (changanua msimbo wa QR). Anza na Rais."),
        ("Type each candidate's votes and the rejected ballots. The page adds them up for you.",
         "Andika kura za kila mgombea na kura zilizokataliwa. Ukurasa unajumlisha kwa ajili yako."),
        ("Read the numbers back against the form, add the photo, then tap Send.",
         "Linganisha namba na fomu, weka picha, kisha bonyeza Send (Tuma)."),
        ("Wait until the seat shows “counted” or “with reviewer”. No signal? Keep the page open: it sends by itself when the network returns.",
         "Subiri hadi kiti kionyeshe “counted” (imehesabiwa) au “with reviewer” (kiko kwa mkaguzi). Hakuna mtandao? Acha ukurasa wazi: utatuma wenyewe mtandao ukirudi."),
        (f"Send the other seats in this order: {en}.", f"Tuma viti vingine kwa mpangilio huu: {sw}."),
        ("Made a mistake? Send that seat again with the right numbers. A reviewer will check the change.",
         "Umekosea? Tuma kiti hicho tena na namba sahihi. Mkaguzi ataangalia mabadiliko."),
    ]
    rows = "".join(f'<tr><td class="n">{i}</td><td>{_e(a)}</td><td class="sw" lang="sw">{_e(b)}</td></tr>' for i, (a, b) in enumerate(steps, 1))
    ex = "KT P=120,90,5,3"
    fall = ""
    if sms_number or ussd or help_phone:
        bits_en, bits_sw = [], []
        if sms_number:
            bits_en.append(f"<b>No data? Send a text</b> to <b>{_e(sms_number)}</b> from your registered phone: <code>{_e(ex)}</code> "
                           "(President: each candidate's votes in ballot-paper order, then rejected ballots). Reply <code>KT LIST</code> shows the order.")
            bits_sw.append(f"<b>Hakuna intaneti? Tuma SMS</b> kwenda <b>{_e(sms_number)}</b> kutoka simu uliyosajili: <code>{_e(ex)}</code> "
                           "(Rais: kura za kila mgombea kwa mpangilio wa karatasi ya kura, kisha kura zilizokataliwa). <code>KT LIST</code> inaonyesha mpangilio.")
        if ussd:
            bits_en.append(f"<b>USSD:</b> dial <b>{_e(ussd)}</b> and follow the menu.")
            bits_sw.append(f"<b>USSD:</b> piga <b>{_e(ussd)}</b> na ufuate menyu.")
        if help_phone:
            bits_en.append(f"<b>Need help?</b> Call <b>{_e(help_phone)}</b>.")
            bits_sw.append(f"<b>Msaada?</b> Piga simu <b>{_e(help_phone)}</b>.")
        fall = ('<div class="fall"><table><tr><td>' + "<br>".join(bits_en) + '</td><td class="sw" lang="sw">' + "<br>".join(bits_sw) + "</td></tr></table></div>")
    title = (cfg.get("app") or {}).get("title") or "Results"
    return f"""<section class="page">
<div class="head"><div class="logo" aria-hidden="true"></div><div><h1>{_e(title)}</h1>
<p>Polling station agent guide · <span class="sw" lang="sw">Mwongozo wa wakala wa kituo cha kupigia kura</span></p></div></div>
<div class="who"><div class="qr">{qr.svg(row['link'], label='QR code of your personal link')}</div>
<div><h2>{_e(row.get('station_name'))}</h2><p>Station code / Msimbo wa kituo: <b>{_e(row.get('station_code'))}</b></p>
<p>Agent / Wakala: <b>{_e(row.get('agent_name')) or '—'}</b></p><p class="link">{_e(row['link'])}</p></div></div>
<p class="secret"><b>Keep this page private.</b> The code and link are yours alone: do not share or photograph them. ·
<span class="sw" lang="sw"><b>Weka ukurasa huu siri.</b> Kiungo hiki ni chako peke yako: usimpe mtu wala kukipiga picha.</span></p>
<table><tr><th></th><th>English</th><th lang="sw">Kiswahili</th></tr>{rows}</table>{fall}
{'<div class="sample">SAMPLE</div>' if sample else ''}</section>"""


def build(links_csv, cfg, sms_number="", ussd="", help_phone="", sample=False):
    rows = [r for r in csv.DictReader(open(links_csv, encoding="utf-8")) if r.get("link")]
    if not rows:
        raise core.DataError("the links file has no rows with a link: make it with `manage.py links`")
    seats = [r for r in cfg["races"]]
    accent = (cfg.get("theme") or {}).get("accent") or "#1c68e3"
    body = "".join(page(r, cfg, seats, sms_number, ussd, help_phone, sample) for r in rows)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>Agent guides</title><style>:root{{--accent:{_e(accent)}}}{CSS}{_logo_css(cfg)}</style></head>'
            f'<body>{body}</body></html>'), len(rows)
