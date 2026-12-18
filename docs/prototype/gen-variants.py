#!/usr/bin/env python3
"""Generate the throwaway design-candidates file. Tokens: ⟦i:name⟧ icon, ⟦R⟧ regex, ⟦S⟧ sample SMS, ⟦U⟧ unparsed SMS."""
import re

OUT = "/tmp/opencode/frontend-designs.html"

ICONS = {
    "inbox": '<path d="M3 13h5l1.5 3h5L16 13h5"/><path d="M5.5 5h13L21 13v6H3v-6z"/>',
    "msg": '<path d="M4 5h16v11H9l-5 4z"/>',
    "braces": '<path d="M9 4C7 4 6.5 5 6.5 7v2c0 1.6-.9 3-2.5 3 1.6 0 2.5 1.4 2.5 3v2c0 2 .5 3 2.5 3M15 4c2 0 2.5 1 2.5 3v2c0 1.6.9 3 2.5 3-1.6 0-2.5 1.4-2.5 3v2c0 2-.5 3-2.5 3"/>',
    "sliders": '<path d="M4 7h10M18 7h2M4 17h4M12 17h8"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="17" r="2"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "x": '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>',
    "refresh": '<path d="M20 12a8 8 0 1 1-2.4-5.7"/><path d="M20 4v5h-5"/>',
    "key": '<circle cx="8" cy="15" r="4"/><path d="M11 12l8.5-8.5M16 7l2.5 2.5M13.5 9.5l2 2"/>',
    "alert": '<path d="M12 3.5l9.5 16.5h-19z"/><path d="M12 10v4.5M12 17.2v.01"/>',
    "clock": '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
    "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/>',
    "term": '<path d="M5 7l5 5-5 5M12.5 17.5H19"/>',
    "send": '<path d="M7 17L17 7M9 7h8v8"/>',
    "help": '<circle cx="12" cy="12" r="8.5"/><path d="M9.6 9.6a2.5 2.5 0 1 1 3.4 2.3c-.6.3-1 .8-1 1.5v.4M12 16.8v.01"/>',
    "copy": '<rect x="8.5" y="8.5" width="11" height="11" rx="2"/><path d="M15.5 8.5V4.5h-11v11h4"/>',
    "edit": '<path d="M4.5 19.5h4l10-10-4-4-10 10z"/><path d="M13 7l4 4"/>',
    "archive": '<path d="M3.5 5h17v4h-17zM5 9v10h14V9M10 13h4"/>',
    "spark": '<path d="M12 3.5l2 6.5 6.5 2-6.5 2-2 6.5-2-6.5-6.5-2 6.5-2z"/>',
    "bell": '<path d="M6 16v-5a6 6 0 0 1 12 0v5l1.5 2h-15z"/><path d="M10 21h4"/>',
    "chevl": '<path d="M14.5 6l-6 6 6 6"/>',
    "chevr": '<path d="M9.5 6l6 6-6 6"/>',
    "dot": '<circle cx="12" cy="12" r="3"/>',
}

R = (r'^MERIDIAN: Card \*<span class="rg1">(?P&lt;card&gt;\d{4})</span> charged EGP '
     r'<span class="rg2">(?P&lt;amount&gt;[\d,]+\.\d{2})</span> at '
     r'<span class="rg3">(?P&lt;payee&gt;.+?)</span> '
     r'<span class="rg4">(?P&lt;date&gt;\d{2}-\d{2})</span>')
S = ('MERIDIAN: Card *<mark class="m1">0417</mark> charged EGP <mark class="m2">1,284.50</mark> '
     'at <mark class="m3">KAFR GROCERS</mark> <mark class="m4">18-12</mark> 09:41. Avl bal EGP 23,910.00')
U = 'FASTPAY: Wallet top-up ref 88X1Q received, pending review. Reply STOP to opt out.'

# Synthetic SMS stream shared by every variant: (time, sender, payee, amount, parsed_by, status, kind)
ROWS = [
    ("09:41", "MERIDIAN", "KAFR GROCERS", "−1,284.50", "LLM", "Queued", "q"),
    ("09:12", "NILEBANK", "ORCHID LABS payroll", "+12,000.00", "nilebank-credit", "Dead-lettered", "d"),
    ("08:47", "FASTPAY", "—", "—", "—", "Unparsed SMS", "u"),
    ("08:30", "NILEBANK", "TRAMWAY TOP-UP", "−340.00", "nilebank-debit", "Dead-lettered", "d"),
    ("07:55", "MERIDIAN", "BEAN &amp; LEAF", "−86.25", "meridian-card-charge", "Written · SX-4471", "w"),
    ("07:55", "MERIDIAN", "BEAN &amp; LEAF", "−86.25", "—", "Duplicate", "dup"),
    ("Yest. 21:14", "FASTPAY", "SAYED PHARMACY", "−450.00", "fastpay-payment", "Written · SX-4470", "w"),
    ("Yest. 18:02", "NILEBANK", "DELTA ELECTRIC", "−2,150.00", "nilebank-debit", "Written · SX-4469", "w"),
]


def rows(fmt):
    return "\n".join(fmt(*r) for r in ROWS)


CSS = r"""
:root{color-scheme:light dark}
html,body{background:transparent;margin:0}
body{padding:0 0 4.75rem;font-size:1rem}
.cap{margin:0 0 .6rem;font-size:.8125rem;line-height:1.45;color:var(--muted-foreground,#555)}
.cap b{color:var(--foreground,#111);font-weight:600}
.stage{position:relative;height:40rem;border-radius:.75rem;overflow:hidden}
.variant{display:none;height:100%}
.variant.on{display:block;animation:enter .32s cubic-bezier(.2,.7,.2,1)}
@keyframes enter{from{opacity:0;transform:translateY(.4rem)}to{opacity:1;transform:none}}
@media (prefers-reduced-motion:reduce){.variant.on{animation:none}}
.variant *,.variant *::before,.variant *::after{box-sizing:border-box}
.variant button,.variant input{font:inherit;color:inherit}
.variant button{cursor:pointer}
.variant a{text-decoration:none;color:inherit}
.variant h1,.variant h2,.variant h3,.variant p,.variant ul,.variant ol,.variant dl,.variant dd,.variant pre{margin:0;padding:0}
.variant ul,.variant ol{list-style:none}
.variant table{border-collapse:collapse;width:100%}
.variant mark{color:inherit;border-radius:.2em;padding:0 .12em}
.i{width:1.05em;height:1.05em;flex:none;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round;vertical-align:-.17em}
.amt{font-variant-numeric:tabular-nums lining-nums;white-space:nowrap;text-align:right}
pre{white-space:pre-wrap;word-break:break-all}

/* Floating switcher: inverts the chat theme so it never reads as part of a design */
.switch{position:fixed;left:50%;bottom:.75rem;transform:translateX(-50%);z-index:9;display:flex;align-items:center;gap:.25rem;padding:.3rem;border-radius:999px;
  background:var(--foreground,#151515);color:var(--background,#fafafa);box-shadow:0 .5rem 1.5rem rgb(0 0 0 / .28);font:500 .8125rem/1 var(--font-sans,system-ui,sans-serif);max-width:calc(100% - 1rem)}
.switch button{border:0;background:transparent;color:inherit;font:inherit;cursor:pointer;border-radius:999px;display:inline-flex;align-items:center;gap:.35rem}
.switch .nav{width:2.1rem;height:2.1rem;justify-content:center}
.switch .nav:hover{background:color-mix(in srgb,currentColor 14%,transparent)}
.switch .lbl{min-width:9.5rem;text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-variant-numeric:tabular-nums}
.switch .use{padding:.55rem .9rem;background:var(--primary,#3b5bdb);color:var(--primary-foreground,#fff);margin-left:.2rem;white-space:nowrap}
.switch .use:hover{filter:brightness(1.08)}
.switch .use:disabled{opacity:.6;cursor:default;filter:none}
.switch button:focus-visible{outline:2px solid var(--primary,#3b5bdb);outline-offset:2px}
@media (max-width:30rem){.switch .lbl{min-width:6.5rem;max-width:7.5rem}}

/* ================= A · Ledger Desk ================= */
.va{--paper:#f7f4ee;--side:#ece7dc;--ink:#1f1d1a;--mut:#5a5348;--line:#ddd5c6;--acc:#1d5c43;--acc-h:#164a36;--dan:#9b2c0f;
  background:var(--paper);color:var(--ink);font:400 .875rem/1.5 "Avenir Next",Avenir,"Segoe UI",system-ui,sans-serif}
.va .serif,.va h1,.va h2{font-family:"Iowan Old Style","Palatino Linotype",Palatino,"URW Palladio L",Georgia,serif;font-weight:600;letter-spacing:-.005em}
.a-app{display:grid;grid-template-columns:12.5rem 1fr;height:100%}
.a-side{background:var(--side);border-right:1px solid var(--line);padding:1.25rem .75rem;display:flex;flex-direction:column;gap:1.5rem}
.a-brand{font:600 1.125rem/1 "Iowan Old Style",Palatino,Georgia,serif;padding:0 .5rem}
.a-brand span{color:var(--mut);font-weight:400;margin-left:.25rem}
.a-nav{display:flex;flex-direction:column;gap:.125rem}
.a-nav a{white-space:nowrap;display:flex;align-items:center;gap:.625rem;padding:.5rem;border-radius:.375rem;color:var(--mut)}
.a-nav a:hover{background:#e2dccf;color:var(--ink)}
.a-nav a.on{background:var(--paper);color:var(--ink);font-weight:600;box-shadow:inset 2px 0 0 var(--acc)}
.a-nav a b{margin-left:auto;font-size:.75rem;background:var(--dan);color:#fff;border-radius:999px;padding:.05rem .45rem;font-variant-numeric:tabular-nums}
.a-syn{margin-top:auto;font-size:.75rem;color:var(--mut);padding:0 .5rem;border-top:1px solid var(--line);padding-top:.75rem}
.a-main{overflow:auto;padding:1.75rem 2rem 2.5rem;display:flex;flex-direction:column;gap:1rem}
.a-head h1{font-size:1.75rem;line-height:1.15}
.a-head p{color:var(--mut);margin-top:.25rem}
.a-card{background:#fffdf9;border:1px solid var(--line);border-radius:.5rem;padding:1rem 1.125rem;display:flex;flex-direction:column;gap:.75rem}
.a-card.urgent{border-color:#d9a38f;box-shadow:inset 3px 0 0 var(--dan)}
.a-ct{display:flex;align-items:center;gap:.5rem;flex-wrap:wrap}
.a-ct h2{font-size:1.0625rem}
.a-ct .i{color:var(--mut)}
.urgent .a-ct .i{color:var(--dan)}
.a-ct time{margin-left:auto;color:var(--mut);font-size:.8125rem;font-variant-numeric:tabular-nums}
.a-tag{font-size:.75rem;border:1px solid var(--line);border-radius:999px;padding:.05rem .5rem;color:var(--mut)}
.a-sms{font:.8125rem/1.55 ui-monospace,"SF Mono",Menlo,Consolas,monospace;background:var(--paper);border-radius:.375rem;padding:.625rem .75rem}
.va .m1{background:#dfe8f8}.va .m2{background:#f8e1bd}.va .m3{background:#d6ecdd}.va .m4{background:#efdcef}
.a-code{font:.8125rem/1.55 ui-monospace,"SF Mono",Menlo,Consolas,monospace;background:#22201c;color:#efe9de;border-radius:.375rem;padding:.625rem .75rem}
.va .rg1{color:#a9c4f5}.va .rg2{color:#f3c37a}.va .rg3{color:#9ad6ad}.va .rg4{color:#e3a9e2}
.a-dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:.5rem;border-top:1px dashed var(--line);padding-top:.75rem}
.a-dl dt{font-size:.75rem;color:var(--mut)}
.a-dl dd{font-weight:600}
.a-dl .amt{text-align:left}
.a-note{color:var(--mut);font-size:.8125rem}
.a-row{display:flex;gap:.5rem;flex-wrap:wrap;align-items:center}
.a-btn{display:inline-flex;align-items:center;gap:.4rem;padding:.45rem .8rem;border-radius:.375rem;border:1px solid var(--line);background:#fffdf9;font-weight:500}
.a-btn:hover{background:var(--side);border-color:#cfc5b2}
.a-btn.pri{background:var(--acc);border-color:var(--acc);color:#fff}
.a-btn.pri:hover{background:var(--acc-h)}
.a-btn.dan{color:var(--dan);border-color:transparent;background:transparent}
.a-btn.dan:hover{background:#f6e4dc}
.a-btn.sm{padding:.25rem .6rem;font-size:.8125rem}
.a-btn:disabled{color:var(--mut);background:transparent;cursor:not-allowed}
.va :focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.a-in{flex:1;min-width:10rem;padding:.45rem .65rem;border:1px solid #c9bfac;border-radius:.375rem;background:#fff}
.a-dead li{display:grid;grid-template-columns:5.5rem 1fr auto auto;gap:.75rem;align-items:center;padding:.4rem 0;border-bottom:1px solid #eee7da}
.a-dead li:last-child{border:0}
.a-dead .who{color:var(--mut);font-size:.8125rem}
.pos{color:#1d5c43}
.a-h2{font-size:1.25rem;margin-top:1rem}
.a-t th{font-weight:500;color:var(--mut);font-size:.75rem;text-align:left;padding:.4rem .5rem;border-bottom:1px solid var(--ink)}
.a-t td{padding:.5rem;border-bottom:1px solid var(--line);vertical-align:baseline}
.a-t th.amt{text-align:right}
.a-t tbody tr:hover{background:#efe9dd}
.a-t .t{color:var(--mut);font-variant-numeric:tabular-nums;white-space:nowrap}
.a-t .by{font:.75rem ui-monospace,Menlo,Consolas,monospace;color:var(--mut)}
.a-st{display:inline-flex;align-items:center;gap:.35rem;font-size:.8125rem;white-space:nowrap}
.a-st::before{content:"";width:.5rem;height:.5rem;border-radius:50%;background:currentColor}
.a-st.w{color:#1d5c43}.a-st.d{color:var(--dan)}.a-st.q{color:#7a5200}.a-st.u{color:#6b3fa0}.a-st.dup{color:var(--mut)}
.a-t tr.dim td{color:var(--mut)}
@media (max-width:40rem){
  .a-app{grid-template-columns:1fr;grid-template-rows:auto 1fr}
  .a-side{flex-direction:row;align-items:center;padding:.5rem .75rem;gap:.75rem;border-right:0;border-bottom:1px solid var(--line);overflow-x:auto}
  .a-nav{flex-direction:row}.a-nav a span{display:none}.a-nav a.on span{display:inline}
  .a-syn{display:none}.a-brand{white-space:nowrap}
  .a-main{padding:1.25rem 1rem 2rem}
  .a-dl{grid-template-columns:repeat(2,minmax(0,1fr))}
  .a-dead li{grid-template-columns:1fr auto;}
  .a-dead .who{grid-column:1/-1}
  .a-t .hide{display:none}
}

/* ================= B · Triage ================= */
.vb{--bg:#0f1116;--pan:#151821;--rai:#1c202a;--line:#2a303c;--tx:#e7e9ee;--mut:#9ba3b4;--ok:#4ad395;--bad:#ff8b80;--amb:#f3b641;
  background:var(--bg);color:var(--tx);font:400 .875rem/1.5 "SF Pro Text","Segoe UI Variable Text","Segoe UI",system-ui,sans-serif}
.vb .mono,.vb pre,.vb code{font-family:"JetBrains Mono","SF Mono",ui-monospace,Menlo,Consolas,monospace}
.b-app{display:grid;grid-template-columns:3.5rem 15.5rem 1fr;height:100%}
.b-body>*,.a-main>*{flex-shrink:0}
.b-rail{display:flex;flex-direction:column;align-items:center;gap:.375rem;padding:.875rem 0;border-right:1px solid var(--line)}
.b-logo{width:2rem;height:2rem;border-radius:.5rem;background:var(--tx);color:var(--bg);display:grid;place-items:center;font-weight:700;margin-bottom:.75rem}
.b-rail a{position:relative;width:2.5rem;height:2.5rem;display:grid;place-items:center;border-radius:.5rem;color:var(--mut);font-size:1.125rem}
.b-rail a:hover{background:var(--rai);color:var(--tx)}
.b-rail a.on{background:var(--rai);color:var(--tx)}
.b-rail a.on::before{content:"";position:absolute;left:-.5rem;top:.6rem;bottom:.6rem;width:2px;border-radius:2px;background:var(--amb)}
.b-rail .dotc{position:absolute;top:.45rem;right:.45rem;width:.45rem;height:.45rem;border-radius:50%;background:var(--bad)}
.b-rail .sp{flex:1}
.b-list{background:var(--pan);border-right:1px solid var(--line);overflow:auto;display:flex;flex-direction:column}
.b-lh{display:flex;align-items:center;gap:.5rem;padding:1rem 1rem .75rem}
.b-lh h1{font-size:1rem;font-weight:600}
.b-count{font-size:.75rem;background:var(--rai);border-radius:999px;padding:0 .45rem;color:var(--tx);font-variant-numeric:tabular-nums}
.b-seg{display:flex;gap:.125rem;margin:0 1rem .5rem;background:var(--bg);border-radius:.45rem;padding:.15rem}
.b-seg button{flex:1;border:0;background:transparent;color:var(--mut);padding:.3rem;border-radius:.35rem;font-size:.8125rem}
.b-seg button[aria-pressed=true]{background:var(--rai);color:var(--tx)}
.b-seg button:hover{color:var(--tx)}
.b-q li{display:grid;grid-template-columns:1.25rem 1fr auto;gap:.625rem;padding:.75rem 1rem;border-left:2px solid transparent;cursor:pointer}
.b-q li:hover{background:#1a1e27}
.b-q li.sel{background:var(--rai);border-left-color:var(--amb)}
.b-q li>.i{margin-top:.15rem;color:var(--mut)}
.b-q li.crit>.i{color:var(--bad)}
.b-q b{display:block;font-weight:600;font-size:.875rem}
.b-q span{display:block;color:var(--mut);font-size:.8125rem}
.b-q time{color:var(--mut);font-size:.75rem;font-variant-numeric:tabular-nums}
.b-chip{margin-top:.4rem;display:inline-flex;align-items:center;gap:.35rem;border:1px solid var(--line);background:var(--bg);border-radius:.35rem;padding:.2rem .55rem;font-size:.8125rem}
.b-chip:hover{border-color:var(--mut)}
.b-sub{font-size:.8125rem;font-weight:600;color:var(--mut);padding:1rem 1rem .25rem;border-top:1px solid var(--line);margin-top:.5rem}
.b-sms li{display:grid;grid-template-columns:.5rem 1fr auto;gap:.6rem;align-items:center;padding:.4rem 1rem;font-size:.8125rem}
.b-sms li:hover{background:#1a1e27}
.b-sms .s{width:.5rem;height:.5rem;border-radius:50%;background:var(--ok)}
.b-sms .s.d{background:var(--bad)}.b-sms .s.q{background:var(--amb)}.b-sms .s.u{background:#b59cff}.b-sms .s.dup{background:transparent;border:1px solid var(--mut)}
.b-sms .nm{overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.b-sms .nm em{font-style:normal;color:var(--mut)}
.b-sms li.dim{color:var(--mut)}
.b-det{display:flex;flex-direction:column;min-width:0;min-height:0}
.b-dh{padding:1rem 1.5rem;border-bottom:1px solid var(--line)}
.b-dh h2{font-size:1.125rem;font-weight:600}
.b-dh p{color:var(--mut);margin-top:.2rem}
.b-dh code{color:var(--tx);font-size:.8125rem}
.b-body{flex:1;overflow:auto;padding:1.25rem 1.5rem;display:flex;flex-direction:column;gap:.5rem}
.b-body h3{font-size:.8125rem;font-weight:600;color:var(--mut);margin-top:.75rem}
.b-body h3:first-child{margin-top:0}
.b-box{background:var(--pan);border:1px solid var(--line);border-radius:.5rem;padding:.75rem .875rem;font:.8125rem/1.6 "JetBrains Mono","SF Mono",ui-monospace,Menlo,monospace}
.vb .m1{background:#25385c}.vb .m2{background:#4a3a18}.vb .m3{background:#1c4634}.vb .m4{background:#45244a}
.vb .rg1{color:#93b8ff}.vb .rg2{color:#f3c165}.vb .rg3{color:#6fdca6}.vb .rg4{color:#e59ce0}
.b-leg{display:flex;flex-wrap:wrap;gap:.35rem .9rem;font-size:.8125rem;color:var(--mut)}
.b-leg li{display:flex;align-items:center;gap:.35rem}
.b-leg i{width:.6rem;height:.6rem;border-radius:2px}
.b-leg b{color:var(--tx);font-weight:500}
.b-tpl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--line);border:1px solid var(--line);border-radius:.5rem;overflow:hidden}
.b-tpl div{background:var(--pan);padding:.5rem .75rem}
.b-tpl dt{font-size:.75rem;color:var(--mut)}
.b-tpl .amt{text-align:left}
.b-test td{padding:.45rem .5rem;border-bottom:1px solid var(--line);font-size:.8125rem;vertical-align:top}
.b-test tr:last-child td{border:0}
.b-test .ok{color:var(--ok)}.b-test .no{color:var(--mut)}
.b-test .t{color:var(--mut);white-space:nowrap;font-variant-numeric:tabular-nums}
.b-foot{display:flex;gap:.5rem;align-items:center;justify-content:flex-end;padding:.75rem 1.5rem;border-top:1px solid var(--line);background:var(--pan)}
.b-syn{float:right;margin-left:1rem;font-size:.75rem;color:var(--mut)}
.b-btn{white-space:nowrap;display:inline-flex;align-items:center;gap:.4rem;padding:.5rem .85rem;border-radius:.45rem;border:1px solid var(--line);background:var(--rai)}
.b-btn:hover{border-color:var(--mut)}
.b-btn.ghost{background:transparent;border-color:transparent;color:var(--bad)}
.b-btn.ghost:hover{background:#2a1a1c}
.b-btn.pri{background:var(--ok);border-color:var(--ok);color:#06210f;font-weight:600}
.b-btn.pri:hover{background:#6be0aa}
.vb kbd{font:.6875rem ui-monospace,Menlo,monospace;border:1px solid currentColor;border-radius:.25rem;padding:0 .25rem;opacity:.85}
.vb :focus-visible{outline:2px solid var(--amb);outline-offset:2px}
@media (max-width:44rem){
  .b-app{grid-template-columns:1fr;grid-template-rows:auto 1fr;overflow:auto;height:100%}
  .b-rail{flex-direction:row;padding:.4rem .75rem;border-right:0;border-bottom:1px solid var(--line)}
  .b-logo{margin:0 .5rem 0 0}.b-rail a.on::before{display:none}
  .b-list{overflow:visible;border-right:0}
  .b-sub,.b-sms{display:none}
  .b-det{min-height:auto}.b-body{overflow:visible}
  .b-tpl{grid-template-columns:repeat(2,minmax(0,1fr))}
  .b-foot{position:sticky;bottom:0;padding:.75rem 1rem}.b-foot .pri{flex:1;justify-content:center}.b-foot kbd{display:none}.b-syn{float:none;display:block;margin:0 0 .25rem}
}

/* ================= C · Pocket ================= */
.vc{--bg:#eef1f4;--card:#fff;--tx:#0f141a;--mut:#4a5562;--line:#dde2e8;--acc:#1d4ed8;--dan:#b42318;
  background:var(--bg);color:var(--tx);font:400 .9375rem/1.5 ui-rounded,"SF Pro Rounded","Nunito","Avenir Next",system-ui,sans-serif}
.c-app{height:100%;display:flex;flex-direction:column}
.c-scroll{flex:1;overflow:auto}
.c-col{max-width:27rem;margin:0 auto;padding:1rem 1rem 1.5rem}
.c-top{display:flex;justify-content:space-between;align-items:center;font-size:.8125rem;color:var(--mut)}
.c-top b{color:var(--tx);font-size:.9375rem}
.c-h1{font-size:1.75rem;font-weight:700;letter-spacing:-.02em;margin-top:1.25rem!important}
.c-lead{color:var(--mut)}
.c-deck{position:relative;margin:1rem 0 1.75rem;padding-bottom:.75rem}
.c-deck::before,.c-deck::after{content:"";position:absolute;left:.75rem;right:.75rem;bottom:.375rem;height:2rem;background:#f8f9fb;border:1px solid var(--line);border-radius:1.25rem;z-index:0}
.c-deck::after{left:1.5rem;right:1.5rem;bottom:0;background:#f3f5f8}
.c-card{position:relative;z-index:1;background:var(--card);border:1px solid var(--line);border-radius:1.25rem;padding:1.125rem;box-shadow:0 .5rem 1.25rem rgb(15 20 26 / .08);display:flex;flex-direction:column;gap:.875rem}
.c-meta{display:flex;justify-content:space-between;align-items:center;font-size:.8125rem;color:var(--mut);font-variant-numeric:tabular-nums}
.c-pill{display:inline-flex;align-items:center;gap:.35rem;background:#e8eefc;color:#1a3fae;border-radius:999px;padding:.15rem .6rem;font-weight:600}
.c-card h2{font-size:1.1875rem;font-weight:700;letter-spacing:-.01em;line-height:1.3}
.c-sms{font-size:.875rem;line-height:1.6;background:var(--bg);border-radius:.875rem;padding:.75rem .875rem}
.vc .m1{background:#dbe6ff}.vc .m2{background:#ffe2b8}.vc .m3{background:#d3f1de}.vc .m4{background:#f1dcf3}
.vc .rg1{color:#9ec0ff}.vc .rg2{color:#ffc978}.vc .rg3{color:#86e0aa}.vc .rg4{color:#eaa6e8}
.c-fields{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.5rem}
.c-fields span{display:block;font-size:.75rem;color:var(--mut)}
.c-fields b{font-weight:700}
.c-fields .amt{text-align:left;display:block}
.c-det summary{cursor:pointer;font-size:.875rem;font-weight:600;color:var(--acc);list-style:none;display:flex;align-items:center;gap:.35rem}
.c-det summary::-webkit-details-marker{display:none}
.c-det[open] summary .i{transform:rotate(90deg)}
.c-det pre{margin-top:.5rem!important;background:#111827;color:#e5e7eb;border-radius:.75rem;padding:.75rem;font:.75rem/1.55 ui-monospace,"SF Mono",Menlo,monospace}
.c-big{display:flex;align-items:center;justify-content:center;gap:.5rem;width:100%;min-height:3rem;border-radius:.875rem;border:1px solid var(--line);background:var(--card);font-weight:700;font-size:.9375rem}
.c-big:hover{background:#f5f7fa}
.c-big.pri{background:var(--acc);border-color:var(--acc);color:#fff;min-height:3.25rem}
.c-big.pri:hover{background:#1a43bd}
.c-big.dan{color:var(--dan)}
.c-big:disabled{background:transparent;color:var(--mut);border-style:dashed;cursor:not-allowed}
.c-two{display:grid;grid-template-columns:1fr 1fr;gap:.5rem;margin-top:-.375rem}
.c-h2{font-size:1rem;font-weight:700;margin:0 0 .625rem!important}
.c-next{display:flex;flex-direction:column;gap:.625rem;margin-bottom:1.75rem!important}
.c-next li{background:var(--card);border:1px solid var(--line);border-radius:1rem;padding:.875rem;display:grid;grid-template-columns:2.25rem 1fr;gap:.25rem .75rem}
.c-ic{width:2.25rem;height:2.25rem;border-radius:.75rem;display:grid;place-items:center;background:var(--bg);font-size:1.1rem;color:var(--mut)}
.c-ic.r{background:#fde8e6;color:var(--dan)}
.c-next b{font-weight:700;align-self:center}
.c-next p{grid-column:2;color:var(--mut);font-size:.8125rem}
.c-next .act{grid-column:1/-1;display:flex;gap:.5rem;margin-top:.5rem}
.c-next .act .c-big{min-height:2.75rem}
.c-in{flex:1;min-width:0;border:1px solid #c5ccd6;border-radius:.875rem;padding:0 .875rem;min-height:2.75rem;background:#fff}
.c-feed{background:var(--card);border:1px solid var(--line);border-radius:1rem;overflow:hidden}
.c-feed li{display:grid;grid-template-columns:1fr auto;gap:.1rem .75rem;padding:.7rem .875rem;border-bottom:1px solid var(--line)}
.c-feed li:last-child{border:0}
.c-feed li:hover{background:#f7f9fb}
.c-feed b{font-weight:600}
.c-feed .sub{font-size:.8125rem;color:var(--mut)}
.c-feed .st{font-size:.8125rem;text-align:right;white-space:nowrap}
.c-feed .st.d{color:var(--dan)}.c-feed .st.q{color:#8a5a00}.c-feed .st.u{color:#6b3fa0}.c-feed .st.w,.c-feed .st.dup{color:var(--mut)}
.c-feed li.dim b,.c-feed li.dim .amt{color:var(--mut)}
.c-syn{font-size:.75rem;color:var(--mut);text-align:center;margin-top:1rem!important}
.c-tabs{display:grid;grid-template-columns:repeat(4,1fr);background:var(--card);border-top:1px solid var(--line);padding:.375rem .5rem .5rem}
.c-tabs a{display:flex;flex-direction:column;align-items:center;gap:.15rem;font-size:.75rem;color:var(--mut);padding:.35rem;border-radius:.75rem;position:relative}
.c-tabs a .i{font-size:1.25rem}
.c-tabs a:hover{color:var(--tx)}
.c-tabs a.on{color:var(--acc);font-weight:700}
.c-tabs a b{position:absolute;top:.1rem;left:calc(50% + .45rem);background:var(--dan);color:#fff;border-radius:999px;font-size:.6875rem;padding:0 .35rem;font-variant-numeric:tabular-nums}
.vc :focus-visible{outline:2px solid var(--acc);outline-offset:2px}

/* ================= D · Console ================= */
.vd{--bg:#0b0d0b;--pan:#121612;--sel:#1a2318;--line:#263024;--tx:#d5dfd0;--mut:#8d9a89;--grn:#9fe870;--amb:#f2c25c;--red:#ff8f80;--vio:#c6a8ff;
  background:var(--bg);color:var(--tx);font:400 .8125rem/1.6 "Berkeley Mono","JetBrains Mono","IBM Plex Mono",ui-monospace,"SF Mono",Menlo,Consolas,monospace}
.d-app{height:100%;display:grid;grid-template-rows:auto 1fr auto}
.d-top{padding:1rem 1.25rem .75rem;border-bottom:1px solid var(--line);background:var(--pan)}
.d-prompt{display:flex;align-items:center;gap:.6rem;border:1px solid var(--grn);border-radius:.375rem;padding:.55rem .75rem;background:var(--bg)}
.d-prompt .i{color:var(--grn)}
.d-prompt .caret{width:.55rem;height:1.05rem;background:var(--grn);margin-left:-.4rem}
.d-prompt kbd{margin-left:auto}
.vd kbd{font:inherit;font-size:.75rem;color:var(--tx);border:1px solid var(--line);border-bottom-width:2px;border-radius:.25rem;padding:0 .3rem;background:var(--pan)}
.d-pal{margin-top:.5rem!important;border:1px solid var(--line);border-radius:.375rem;overflow:hidden}
.d-pal li{display:grid;grid-template-columns:7.5rem 1fr auto;gap:.75rem;align-items:center;padding:.3rem .75rem;color:var(--mut);cursor:pointer}
.d-pal li:hover{background:#151b14;color:var(--tx)}
.d-pal li.sel{background:var(--sel);color:var(--tx);box-shadow:inset 2px 0 0 var(--grn)}
.d-pal .c{color:var(--grn)}
.d-main{overflow:auto;padding:1rem 1.25rem 1.5rem}
.d-main h1,.d-main h2{font-size:.8125rem;font-weight:700;color:var(--tx);display:flex;gap:.5rem;align-items:center}
.d-main h1 span{color:var(--bg);background:var(--amb);padding:0 .35rem;border-radius:.2rem}
.d-main h2{margin-top:1.25rem!important;padding-top:.75rem;border-top:1px dashed var(--line)}
.d-needs{margin-top:.5rem!important}
.d-needs li{display:grid;grid-template-columns:1.75rem 1fr;padding:.5rem .5rem;border-radius:.25rem}
.d-needs li:hover{background:#111611}
.d-needs li.sel{background:var(--sel)}
.d-n{color:var(--mut)}
.sel .d-n{color:var(--grn)}
.d-needs p{margin:0}
.t-w{color:var(--amb)}.t-r{color:var(--red)}.t-v{color:var(--vio)}
.d-needs u{text-decoration:none;border-bottom:1px dotted var(--mut)}
.d-pre{margin:.4rem 0!important;padding:.5rem .65rem;border-left:2px solid var(--line);color:#e9eee6}
.vd .rg1{color:#9cc2ff}.vd .rg2{color:var(--amb)}.vd .rg3{color:var(--grn)}.vd .rg4{color:#f0a6ec}
.d-sms{color:var(--mut)}
.vd .m1,.vd .m2,.vd .m3,.vd .m4{background:transparent;padding:0}
.vd .m1{color:#9cc2ff}.vd .m2{color:var(--amb)}.vd .m3{color:var(--grn)}.vd .m4{color:#f0a6ec}
.d-keys{color:var(--mut);margin-top:.35rem!important;display:flex;flex-wrap:wrap;gap:.25rem .9rem;align-items:center}
.d-in{background:var(--bg);border:1px solid var(--line);border-radius:.25rem;padding:.15rem .5rem;min-width:14rem;color:var(--tx)}
.d-in:focus{border-color:var(--grn);outline:0}
.d-tail{margin-top:.4rem}
.d-tail td{padding:.15rem .9rem .15rem 0;white-space:nowrap;vertical-align:top}
.d-tail tr:hover td{background:#111611}
.d-tail .t{color:var(--mut)}
.d-tail .by{color:var(--mut)}
.d-tail .w{color:var(--mut)}.d-tail .d{color:var(--red)}.d-tail .q{color:var(--amb)}.d-tail .u{color:var(--vio)}
.d-tail tr.dim td{color:#6f7b6c}
.d-tail tr.dim td{color:var(--mut)}
.d-tail .amt{padding-right:1.25rem}
.d-status{display:flex;gap:1rem;align-items:center;padding:.35rem 1.25rem;border-top:1px solid var(--line);background:var(--pan);color:var(--mut);white-space:nowrap;overflow-x:auto}
.d-status a:hover{color:var(--tx)}
.d-status a.on{color:var(--bg);background:var(--grn);padding:0 .4rem;border-radius:.2rem}
.d-status .sp{flex:1}
.vd :focus-visible{outline:1px solid var(--grn);outline-offset:2px}
@media (max-width:40rem){
  .d-pal li{grid-template-columns:5.5rem 1fr}.d-pal kbd{display:none}
  .d-tail .hide{display:none}
  .d-in{min-width:0;width:100%}
  .d-status .keys{display:none}
}

/* ================= E · Register ================= */
.ve{--bg:#fafaf8;--tx:#121212;--mut:#555;--line:#deded9;--flag:#b93a14;--soft:#fbeee8;
  background:var(--bg);color:var(--tx);font:400 .8125rem/1.45 "Helvetica Neue","Nimbus Sans","TeX Gyre Heros",Helvetica,sans-serif}
.e-app{height:100%;display:grid;grid-template-rows:auto auto auto 1fr}
.e-top{display:flex;align-items:flex-end;gap:2rem;padding:1rem 1.5rem 0;border-bottom:2px solid var(--tx)}
.e-brand{font-weight:700;font-size:1.125rem;letter-spacing:-.02em;padding-bottom:.6rem}
.e-tabs{display:flex;gap:1.5rem}
.e-tabs a{padding:.4rem 0 .6rem;color:var(--mut);border-bottom:3px solid transparent;margin-bottom:-2px;font-weight:500}
.e-tabs a:hover{color:var(--tx)}
.e-tabs a.on{color:var(--tx);border-color:var(--flag);font-weight:700}
.e-syn{margin-left:auto;padding-bottom:.6rem;color:var(--mut);font-size:.75rem}
.e-bar{display:flex;gap:.75rem;align-items:center;padding:.75rem 1.5rem;flex-wrap:wrap}
.e-bar h1{font-size:1.375rem;font-weight:700;letter-spacing:-.025em;margin-right:.5rem}
.e-chips{display:flex;gap:.25rem}
.e-chips button{border:1px solid var(--line);background:#fff;padding:.25rem .6rem;border-radius:.25rem}
.e-chips button:hover{border-color:var(--tx)}
.e-chips button[aria-pressed=true]{background:var(--tx);border-color:var(--tx);color:#fff}
.e-search{margin-left:auto;display:flex;align-items:center;gap:.4rem;border:1px solid var(--line);background:#fff;padding:.25rem .5rem;border-radius:.25rem;color:var(--mut)}
.e-search input{border:0;outline:0;background:transparent;width:13rem}
.e-batch{display:flex;align-items:center;gap:.75rem;padding:.45rem 1.5rem;background:var(--tx);color:#fff;font-size:.8125rem}
.e-batch .m{color:#c9c9c9}
.e-batch button{border:1px solid #fff;background:transparent;color:#fff;padding:.2rem .6rem;border-radius:.25rem;display:inline-flex;gap:.35rem;align-items:center}
.e-batch button:hover{background:#fff;color:var(--tx)}
.e-scroll{overflow:auto}
.e-t th{text-align:left;font-weight:500;color:var(--mut);font-size:.75rem;padding:.5rem .5rem;border-bottom:1px solid var(--tx);position:sticky;top:0;background:var(--bg);z-index:1}
.e-t th:first-child,.e-t td:first-child{padding-left:1.5rem}
.e-t th:last-child,.e-t td:last-child{padding-right:1.5rem}
.e-t th.amt{text-align:right}
.e-t td{padding:.55rem .5rem;border-bottom:1px solid var(--line);vertical-align:middle}
.e-t tbody tr:hover td{background:#f1f1ee}
.e-t .t{color:var(--mut);font-variant-numeric:tabular-nums;white-space:nowrap}
.e-t .by{font:.75rem ui-monospace,Menlo,Consolas,monospace;color:var(--mut)}
.e-t input[type=checkbox]{accent-color:var(--tx);width:.95rem;height:.95rem;vertical-align:middle}
.e-grp th{position:static;background:transparent;color:var(--tx);font-size:.8125rem;font-weight:700;border-bottom:1px solid var(--line);padding-top:1rem}
.e-grp th span{color:var(--mut);font-weight:400;margin-left:.5rem}
.e-t tr.f td{background:var(--soft)}
.e-t tr.f td:first-child{box-shadow:inset 3px 0 0 var(--flag)}
.e-t tr.f:hover td{background:#f7e3da}
.e-t tr.chk td{background:#f3ddd2}
.e-st{font-size:.75rem;font-weight:700;white-space:nowrap}
.e-st.d,.e-st.u,.e-st.sys{color:var(--flag)}.e-st.q{color:#7a5200}.e-st.w{color:var(--mut);font-weight:400}.e-st.dup{color:var(--mut);font-weight:400}
.e-t tr.dim td{color:var(--mut)}
.e-act{display:inline-flex;align-items:center;gap:.35rem;padding:.25rem .6rem;border:1px solid var(--tx);background:#fff;border-radius:.25rem;white-space:nowrap}
.e-act:hover{background:var(--tx);color:#fff}
.e-act.pri{background:var(--flag);border-color:var(--flag);color:#fff}
.e-act.pri:hover{background:#9a2f0f}
.e-act.ghost{border-color:transparent;background:transparent;color:var(--flag)}
.e-act.ghost:hover{background:#f3ddd2;color:var(--flag)}
.e-tok{display:flex;gap:.4rem;align-items:center}
.e-tok input{border:1px solid #bdbdb6;background:#fff;border-radius:.25rem;padding:.25rem .5rem;width:6.5rem;min-width:0}
@media (max-width:52rem){.e-t .hide2{display:none}}
@media (max-width:30rem){.e-t .hide3{display:none}
  .e-t{min-width:31rem}.e-exp-in{max-width:100vw}.e-act{padding:.25rem .45rem}}
.e-exp td{background:#fff!important;padding:0!important}
.e-exp-in{display:grid;grid-template-columns:1.2fr 1fr;gap:1rem 1.5rem;padding:1rem 1.5rem 1.125rem 2.25rem!important;border-left:3px solid var(--flag)}
.e-exp h3{font-size:.75rem;font-weight:500;color:var(--mut);margin-bottom:.3rem!important}
.e-exp .sms{word-break:break-word;font:.75rem/1.55 ui-monospace,Menlo,Consolas,monospace;margin-bottom:.75rem!important}
.ve .m1{background:#dfe7f7}.ve .m2{background:#fde3bf}.ve .m3{background:#d7eedf}.ve .m4{background:#f0dbf0}
.ve .rg1{color:#9fbdf5}.ve .rg2{color:#f5c47c}.ve .rg3{color:#93d9ad}.ve .rg4{color:#e8a9e6}
.e-exp pre{font:.75rem/1.55 ui-monospace,Menlo,Consolas,monospace;background:var(--tx);color:#eee;padding:.6rem .75rem;border-radius:.25rem}
.e-kv{display:grid;grid-template-columns:auto 1fr;gap:.25rem 1rem;margin-bottom:.75rem!important}
.e-kv dt{color:var(--mut)}
.e-kv dd{font-weight:700}
.e-kv .amt{text-align:left}
.e-exp .row{display:flex;gap:.4rem;flex-wrap:wrap}
.e-exp .note{color:var(--mut);margin-bottom:.75rem!important}
.ve :focus-visible{outline:2px solid var(--flag);outline-offset:2px}
@media (max-width:44rem){
  .e-top{gap:1rem;padding:.75rem 1rem 0;flex-wrap:wrap}.e-syn{display:none}
  .e-bar{padding:.6rem 1rem}.e-search{margin-left:0;width:100%}.e-search input{width:100%}
  .e-batch{padding:.45rem 1rem;flex-wrap:wrap}
  .e-t .hide{display:none}
  .e-t th:first-child,.e-t td:first-child{padding-left:1rem}
  .e-t th:last-child,.e-t td:last-child{padding-right:1rem}
  .e-exp-in{grid-template-columns:1fr;padding:1rem!important}
  .e-tok{flex-direction:column;align-items:stretch}.e-tok input{width:100%}
  .e-t td{padding:.5rem .35rem}
}

/* ================= F · Pipeline ================= */
.vf{--bg:#0e1726;--col:#132036;--card:#1a2943;--line:#2a3d5e;--tx:#e9eef6;--mut:#a3b2c9;--cy:#67d4e8;--amb:#f5c35b;--red:#ff9a8a;--ok:#7fe0a6;
  background:var(--bg);color:var(--tx);font:400 .8125rem/1.5 "IBM Plex Sans","Fira Sans","Segoe UI",system-ui,sans-serif}
.vf pre,.vf .mono{font-family:"IBM Plex Mono","Fira Code",ui-monospace,Menlo,Consolas,monospace}
.f-app{height:100%;display:grid;grid-template-rows:auto auto 1fr}
.f-top{display:flex;align-items:center;gap:1rem;padding:.875rem 1.25rem;border-bottom:1px solid var(--line)}
.f-crumb{display:flex;gap:.5rem;align-items:center;color:var(--mut)}
.f-crumb b{color:var(--tx);font-weight:600}
.f-nav{margin-left:auto;display:flex;gap:.25rem}
.f-nav a{padding:.3rem .65rem;border-radius:.375rem;color:var(--mut)}
.f-nav a:hover{color:var(--tx);background:var(--col)}
.f-nav a.on{color:var(--tx);background:var(--card);box-shadow:inset 0 -2px 0 var(--cy)}
.f-sum{display:flex;gap:1rem;align-items:baseline;padding:.875rem 1.25rem .5rem;flex-wrap:wrap}
.f-sum h1{font-size:1.0625rem;font-weight:600}
.f-sum span{color:var(--mut)}
.f-sum .syn{margin-left:auto;font-size:.75rem}
.f-board{display:grid;grid-template-columns:minmax(8.5rem,.8fr) minmax(9rem,.85fr) minmax(13rem,1.5fr) minmax(11rem,1.1fr);gap:.75rem;padding:.25rem 1.25rem 1.25rem;min-height:0;overflow:auto}
.f-col{background:var(--col);border:1px solid var(--line);border-radius:.625rem;display:flex;flex-direction:column;min-height:0;overflow:auto;position:relative}
.f-col>*{flex-shrink:0}
.f-col>h2{display:flex;align-items:center;gap:.45rem;font-size:.8125rem;font-weight:600;padding:.65rem .75rem;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--col);z-index:1}
.f-col>h2 .i{color:var(--cy)}
.f-col>h2 span{margin-left:auto;color:var(--mut);font-weight:400;font-variant-numeric:tabular-nums}
.f-col.stall>h2{box-shadow:inset 0 2px 0 var(--amb)}
.f-cards{display:flex;flex-direction:column;gap:.5rem;padding:.6rem}
.f-rcv li{display:grid;grid-template-columns:1fr auto;gap:0 .5rem;padding:.4rem .5rem;border-radius:.375rem}
.f-rcv li:hover{background:var(--card)}
.f-rcv b{font-weight:600;font-size:.75rem}
.f-rcv .t{color:var(--mut);font-size:.75rem;text-align:right;font-variant-numeric:tabular-nums}
.f-rcv .amt{text-align:left;grid-column:1/-1;color:var(--mut)}
.f-rcv li.hl{box-shadow:inset 2px 0 0 var(--amb)}
.f-rcv li.dim b{color:var(--mut)}
.f-card{background:var(--card);border:1px solid var(--line);border-radius:.5rem;padding:.65rem .7rem;display:flex;flex-direction:column;gap:.5rem}
.f-card:hover{border-color:#3b5580}
.f-card h3{font-size:.8125rem;font-weight:600;display:flex;gap:.4rem;align-items:flex-start}
.f-card h3 .i{margin-top:.1rem}
.f-card p{color:var(--mut)}
.f-card .sms{font:.6875rem/1.55 "IBM Plex Mono",ui-monospace,Menlo,monospace;color:var(--tx);background:var(--bg);border-radius:.375rem;padding:.45rem .5rem}
.f-card pre{font-size:.6875rem;line-height:1.55;background:var(--bg);border-radius:.375rem;padding:.45rem .5rem}
.vf .m1{background:#26406b}.vf .m2{background:#55421a}.vf .m3{background:#1d4b3c}.vf .m4{background:#4a2b55}
.vf .rg1{color:#9cc2ff}.vf .rg2{color:var(--amb)}.vf .rg3{color:var(--ok)}.vf .rg4{color:#f0a6ec}
.f-kv{display:grid;grid-template-columns:auto 1fr;gap:.1rem .6rem;font-size:.75rem}
.f-kv dt{color:var(--mut)}
.f-kv .amt{text-align:left}
.f-gate{display:flex;gap:.4rem;flex-wrap:wrap}
.f-btn{display:inline-flex;align-items:center;gap:.35rem;padding:.35rem .6rem;border-radius:.375rem;border:1px solid var(--line);background:var(--col);font-size:.75rem;font-weight:500}
.f-btn:hover{border-color:var(--mut)}
.f-btn.pri{background:var(--cy);border-color:var(--cy);color:#04202a;font-weight:600}
.f-btn.pri:hover{background:#8fe2f0}
.f-btn.ghost{background:transparent;border-color:transparent;color:var(--red)}
.f-btn.ghost:hover{background:#2b2232}
.f-btn:disabled{color:var(--mut);border-style:dashed;background:transparent;cursor:not-allowed}
.f-block{background:#2a1f1f;border:1px solid #6b3a35;border-radius:.5rem;padding:.65rem .7rem;display:flex;flex-direction:column;gap:.45rem}
.f-block h3{font-size:.8125rem;font-weight:600;display:flex;gap:.4rem;align-items:center;color:var(--red)}
.f-block p{color:#e0c9c5}
.f-block input{width:100%;border:1px solid #6b3a35;background:var(--bg);border-radius:.375rem;padding:.35rem .5rem;font-size:.75rem}
.f-dl{display:flex;justify-content:space-between;gap:.5rem;align-items:baseline}
.f-dl .amt{font-weight:600}
.f-dl .pos{color:var(--ok)}
.f-done{margin-top:auto;padding:.6rem .75rem;border-top:1px solid var(--line);color:var(--mut);display:flex;gap:.4rem;align-items:center}
.f-done .i{color:var(--ok)}
.vf :focus-visible{outline:2px solid var(--cy);outline-offset:2px}
@media (max-width:40rem){
  .f-board{grid-template-columns:1fr;grid-auto-rows:max-content;overflow:auto}
  .f-col{overflow:visible}
  .f-col>h2{position:static}
  .f-nav a:not(.on){padding:.3rem .4rem}
  .f-crumb span,.f-crumb em{display:none}
  .f-sum .syn{margin-left:0}
}
"""


def a_row(t, snd, payee, amt, by, st, k):
    dim = ' class="dim"' if k == "dup" else ""
    pos = " pos" if amt.startswith("+") else ""
    return (f'<tr{dim}><td class="t hide">{t}</td><td>{snd}</td><td>{payee}</td>'
            f'<td class="amt{pos}">{amt}</td><td class="by hide hide2">{by}</td><td><span class="a-st {k}">{st}</span></td></tr>')


def b_row(t, snd, payee, amt, by, st, k):
    dim = ' class="dim"' if k == "dup" else ""
    p = "" if payee == "—" else f" <em>· {payee}</em>"
    return f'<li{dim} title="{st}"><i class="s {k}"></i><span class="nm">{snd}{p}</span><span class="amt">{amt}</span></li>'


def c_row(t, snd, payee, amt, by, st, k):
    dim = ' class="dim"' if k == "dup" else ""
    via = "LLM" if by == "LLM" else ("no rule matched" if k == "u" else ("not reprocessed" if k == "dup" else f"rule {by}"))
    return (f'<li{dim}><b>{payee if payee != "—" else snd}</b><span class="amt">{amt if amt != "—" else ""}</span>'
            f'<span class="sub">{snd} · {t} · {via}</span><span class="st {k}">{st}</span></li>')


def d_row(t, snd, payee, amt, by, st, k):
    dim = ' class="dim"' if k == "dup" else ""
    return (f'<tr{dim}><td class="t">{t.replace("Yest. ", "−1d ")}</td><td>{snd}</td><td class="amt">{amt}</td>'
            f'<td class="hide">{payee}</td><td class="by hide hide2">{by}</td><td class="{k}">{st.lower()}</td></tr>')


def e_row(t, snd, payee, amt, by, st, k):
    if k in ("d", "u"):
        return ""
    dim = ' class="dim"' if k == "dup" else ""
    return (f'<tr{dim}><td><input type="checkbox" aria-label="Select"></td><td class="t hide">{t}</td><td>{snd}</td><td>{payee}</td>'
            f'<td class="amt">{amt}</td><td class="by hide hide2">{by}</td><td class="hide3"><span class="e-st {k}">{st}</span></td><td></td></tr>')


def f_row(t, snd, payee, amt, by, st, k):
    cls = ' class="hl"' if k in ("d", "u", "q") else (' class="dim"' if k == "dup" else "")
    return (f'<li{cls}><b>{snd}</b><span class="t">{t.replace("Yest. ", "")}</span>'
            f'<span class="amt">{amt if amt != "—" else "no amount"}{" · duplicate" if k == "dup" else ""}</span></li>')


BODY = """
<svg width="0" height="0" style="position:absolute" aria-hidden="true">@@SPRITE@@</svg>
<p class="cap" id="cap"></p>
<div class="stage" id="stage">

<!-- ================= A · Ledger Desk ================= -->
<section class="variant va" data-key="ledger" data-name="Ledger Desk"
 data-cap="Sidebar workbench: Needs-you cards with every action inline, above a statement-style SMS stream. Light: a daytime desk, read like a paper bank statement.">
<div class="a-app">
  <aside class="a-side">
    <div class="a-brand">Securo<span>SMS</span></div>
    <nav class="a-nav">
      <a class="on" href="#">⟦i:inbox⟧<span>Needs you</span><b>4</b></a>
      <a href="#">⟦i:msg⟧<span>SMS</span></a>
      <a href="#">⟦i:braces⟧<span>SMS rules</span></a>
      <a href="#">⟦i:sliders⟧<span>Settings</span></a>
    </nav>
    <p class="a-syn">Synthetic demo data. Senders, payees and amounts are fictional.</p>
  </aside>
  <main class="a-main">
    <header class="a-head"><h1>Needs you</h1><p>4 items. Writes to Securo are paused until the token is rotated.</p></header>

    <article class="a-card urgent">
      <div class="a-ct">⟦i:key⟧<h2>Securo token expired today at 08:02</h2></div>
      <p class="a-note">2 writes are dead-lettered and 1 is queued behind it. Paste the new token from Securo, then re-run.</p>
      <div class="a-row"><input class="a-in" type="password" placeholder="Paste new Securo token" aria-label="New Securo token"><button type="button" class="a-btn pri">⟦i:key⟧Rotate token</button></div>
    </article>

    <article class="a-card">
      <div class="a-ct">⟦i:braces⟧<h2>New SMS rule for MERIDIAN</h2><span class="a-tag">Format variation</span><time>09:41</time></div>
      <p class="a-sms">⟦S⟧</p>
      <pre class="a-code"><code>⟦R⟧</code></pre>
      <dl class="a-dl"><div><dt>Account</dt><dd>Meridian Visa</dd></div><div><dt>Type</dt><dd>Debit</dd></div><div><dt>Amount</dt><dd class="amt">EGP 1,284.50</dd></div><div><dt>Payee</dt><dd>KAFR GROCERS</dd></div></dl>
      <p class="a-note">The LLM proposed this rule. It also matches 3 earlier SMS the LLM parsed this month.</p>
      <div class="a-row"><button type="button" class="a-btn pri">⟦i:check⟧Approve rule</button><button type="button" class="a-btn">⟦i:edit⟧Edit first</button><button type="button" class="a-btn dan">⟦i:x⟧Reject</button></div>
    </article>

    <article class="a-card">
      <div class="a-ct">⟦i:archive⟧<h2>2 dead-lettered Securo writes</h2></div>
      <ul class="a-dead">
        <li><span>NILEBANK</span><span class="who">ORCHID LABS payroll · 09:12</span><span class="amt pos">+12,000.00</span><button type="button" class="a-btn sm">⟦i:refresh⟧Re-run</button></li>
        <li><span>NILEBANK</span><span class="who">TRAMWAY TOP-UP · 08:30</span><span class="amt">−340.00</span><button type="button" class="a-btn sm">⟦i:refresh⟧Re-run</button></li>
      </ul>
      <p class="a-note">Both failed 5 times with “401 token expired”. Rotate the token first.</p>
    </article>

    <article class="a-card">
      <div class="a-ct">⟦i:help⟧<h2>Unparsed SMS from FASTPAY</h2><time>08:47</time></div>
      <p class="a-sms">⟦U⟧</p>
      <p class="a-note">No SMS rule matched and the LLM found no amount. Nothing went to Securo.</p>
      <div class="a-row"><button type="button" class="a-btn">⟦i:braces⟧Write SMS rule</button><button type="button" class="a-btn">Not a transaction</button></div>
    </article>

    <h2 class="a-h2">SMS stream</h2>
    <table class="a-t">
      <thead><tr><th class="hide">Time</th><th>Sender</th><th>Payee</th><th class="amt">EGP</th><th class="hide">Parsed by</th><th>Securo</th></tr></thead>
      <tbody>@@AROWS@@</tbody>
    </table>
  </main>
</div>
</section>

<!-- ================= B · Triage ================= -->
<section class="variant vb" data-key="triage" data-name="Triage"
 data-cap="Mail-client split pane: pick an exception from the queue, decide in a full detail view that tests the regex against history. Dark: evening review at a monitor, where colored regex groups carry the screen.">
<div class="b-app">
  <nav class="b-rail">
    <div class="b-logo">S</div>
    <a class="on" href="#" title="Needs you" aria-label="Needs you">⟦i:inbox⟧<i class="dotc"></i></a>
    <a href="#" title="SMS" aria-label="SMS">⟦i:msg⟧</a>
    <a href="#" title="SMS rules" aria-label="SMS rules">⟦i:braces⟧</a>
    <span class="sp"></span>
    <a href="#" title="Settings" aria-label="Settings">⟦i:sliders⟧</a>
  </nav>
  <section class="b-list">
    <header class="b-lh"><h1>Needs you</h1><span class="b-count">4</span></header>
    <div class="b-seg"><button type="button" aria-pressed="true">All</button><button type="button" aria-pressed="false">Rules</button><button type="button" aria-pressed="false">Delivery</button></div>
    <ul class="b-q">
      <li class="sel">⟦i:braces⟧<div><b>MERIDIAN format variation</b><span>Proposed SMS rule · 3 history matches</span></div><time>09:41</time></li>
      <li class="crit">⟦i:key⟧<div><b>Securo token expired</b><span>Writes paused since 08:02</span><button type="button" class="b-chip">⟦i:key⟧Rotate…</button></div><time>08:02</time></li>
      <li>⟦i:archive⟧<div><b>2 dead-lettered writes</b><span>NILEBANK · 401 token expired</span><button type="button" class="b-chip">⟦i:refresh⟧Re-run 2</button></div><time>09:12</time></li>
      <li>⟦i:help⟧<div><b>Unparsed SMS</b><span>FASTPAY · no amount found</span></div><time>08:47</time></li>
    </ul>
    <h2 class="b-sub">Latest SMS</h2>
    <ul class="b-sms">@@BROWS@@</ul>
  </section>
  <section class="b-det">
    <header class="b-dh"><span class="b-syn">Synthetic demo data</span><h2>MERIDIAN format variation</h2><p>The LLM parsed this SMS and proposes <code>meridian-card-charge-v2</code>, placed after <code>meridian-card-charge</code>.</p></header>
    <div class="b-body">
      <h3>Incoming SMS · 09:41</h3>
      <p class="b-box">⟦S⟧</p>
      <h3>Proposed regex</h3>
      <pre class="b-box">⟦R⟧</pre>
      <ul class="b-leg"><li><i style="background:#93b8ff"></i>card <b>0417</b></li><li><i style="background:#f3c165"></i>amount <b class="amt">1,284.50</b></li><li><i style="background:#6fdca6"></i>payee <b>KAFR GROCERS</b></li><li><i style="background:#e59ce0"></i>date <b>18-12</b></li></ul>
      <h3>Transaction template</h3>
      <dl class="b-tpl"><div><dt>Account</dt><dd>Meridian Visa</dd></div><div><dt>Type</dt><dd>Debit</dd></div><div><dt>Amount</dt><dd class="amt">EGP 1,284.50</dd></div><div><dt>Payee</dt><dd>KAFR GROCERS</dd></div></dl>
      <h3>Tested against the last 30 days of MERIDIAN SMS</h3>
      <table class="b-test">
        <tr><td class="ok">⟦i:check⟧</td><td class="t">12-12</td><td>KAFR GROCERS</td><td class="amt">−312.00</td><td>was LLM, now this rule</td></tr>
        <tr><td class="ok">⟦i:check⟧</td><td class="t">07-12</td><td>GREEN BASKET</td><td class="amt">−96.40</td><td>was LLM, now this rule</td></tr>
        <tr><td class="ok">⟦i:check⟧</td><td class="t">02-12</td><td>NOVA FUEL</td><td class="amt">−700.00</td><td>was LLM, now this rule</td></tr>
        <tr><td class="no">⟦i:dot⟧</td><td class="t">18-12</td><td>BEAN &amp; LEAF</td><td class="amt">−86.25</td><td>unchanged, earlier rule wins</td></tr>
      </table>
    </div>
    <footer class="b-foot"><button type="button" class="b-btn ghost">⟦i:x⟧Reject</button><button type="button" class="b-btn">⟦i:edit⟧Edit</button><button type="button" class="b-btn pri">⟦i:check⟧Approve and enable <kbd>⏎</kbd></button></footer>
  </section>
</div>
</section>

<!-- ================= C · Pocket ================= -->
<section class="variant vc" data-key="pocket" data-name="Pocket"
 data-cap="Single column, one decision at a time with thumb-sized buttons and a bottom tab bar. Light: opened from an ntfy ping on a phone, often in daylight glare.">
<div class="c-app">
  <div class="c-scroll"><div class="c-col">
    <header class="c-top"><b>Securo SMS</b><span>Synthetic demo data</span></header>
    <h1 class="c-h1">Needs you</h1>
    <p class="c-lead">4 decisions, about 2 minutes.</p>
    <div class="c-deck">
      <article class="c-card">
        <div class="c-meta"><span class="c-pill">⟦i:braces⟧New SMS rule</span><span>1 of 4</span></div>
        <h2>MERIDIAN sent a format variation</h2>
        <p class="c-sms">⟦S⟧</p>
        <div class="c-fields"><div><span>Amount</span><b class="amt">EGP 1,284.50</b></div><div><span>Payee</span><b>KAFR GROCERS</b></div><div><span>Account</span><b>Meridian Visa</b></div></div>
        <details class="c-det"><summary>⟦i:chevr⟧Proposed regex</summary><pre>⟦R⟧</pre></details>
        <button type="button" class="c-big pri">⟦i:check⟧Approve SMS rule</button>
        <div class="c-two"><button type="button" class="c-big">⟦i:edit⟧Edit</button><button type="button" class="c-big dan">⟦i:x⟧Reject</button></div>
      </article>
    </div>
    <h2 class="c-h2">Up next</h2>
    <ul class="c-next">
      <li><span class="c-ic r">⟦i:key⟧</span><b>Securo token expired</b><p>Since 08:02. Writes are paused.</p>
        <div class="act"><input class="c-in" type="password" placeholder="Paste new token" aria-label="New Securo token"><button type="button" class="c-big pri" style="width:auto;padding:0 1rem;min-height:2.75rem">Rotate</button></div></li>
      <li><span class="c-ic">⟦i:archive⟧</span><b>2 dead-lettered writes</b><p>NILEBANK · EGP 12,000.00 and 340.00</p>
        <div class="act"><button type="button" class="c-big" disabled>⟦i:refresh⟧Rotate the token first</button></div></li>
      <li><span class="c-ic">⟦i:help⟧</span><b>Unparsed SMS from FASTPAY</b><p>No amount found. Nothing sent to Securo.</p>
        <div class="act"><button type="button" class="c-big">Review</button></div></li>
    </ul>
    <h2 class="c-h2">Today</h2>
    <ul class="c-feed">@@CROWS@@</ul>
  </div></div>
  <nav class="c-tabs">
    <a class="on" href="#">⟦i:inbox⟧Needs you<b>4</b></a>
    <a href="#">⟦i:msg⟧SMS</a>
    <a href="#">⟦i:braces⟧Rules</a>
    <a href="#">⟦i:sliders⟧Settings</a>
  </nav>
</div>
</section>

<!-- ================= D · Console ================= -->
<section class="variant vd" data-key="console" data-name="Console"
 data-cap="Command palette drives everything: navigation and every decision are typed or keyed, and the SMS stream is a log tail. Dark: matches the homelab terminal the owner already lives in.">
<div class="d-app">
  <div class="d-top">
    <div class="d-prompt">⟦i:term⟧<span>approve 1</span><span class="caret"></span><kbd>/</kbd></div>
    <ul class="d-pal">
      <li class="sel"><span class="c">approve 1</span><span>Approve SMS rule meridian-card-charge-v2</span><kbd>a</kbd></li>
      <li><span class="c">edit 1</span><span>Open the regex in the rule editor</span><kbd>e</kbd></li>
      <li><span class="c">reject 1</span><span>Reject; keep sending this format to the LLM</span><kbd>x</kbd></li>
      <li><span class="c">token</span><span>Rotate Securo token (expired 08:02)</span><kbd>t</kbd></li>
      <li><span class="c">rerun 3</span><span>Re-run 2 dead-lettered writes</span><kbd>r</kbd></li>
    </ul>
  </div>
  <main class="d-main">
    <h1>needs you <span>4</span></h1>
    <ol class="d-needs">
      <li class="sel"><span class="d-n">1</span><div>
        <p><b class="t-w">rule?</b> MERIDIAN format variation · LLM proposes <u>meridian-card-charge-v2</u> · 09:41</p>
        <pre class="d-pre">⟦R⟧</pre>
        <p class="d-sms">⟦S⟧</p>
        <p class="d-keys"><span><kbd>a</kbd> approve</span><span><kbd>e</kbd> edit</span><span><kbd>x</kbd> reject</span><span><kbd>j</kbd> next</span></p></div></li>
      <li><span class="d-n">2</span><div>
        <p><b class="t-r">auth</b> Securo token expired 08:02 · writes paused</p>
        <p class="d-keys"><kbd>t</kbd> <input class="d-in" type="password" placeholder="paste new token, ⏎ to save" aria-label="New Securo token"></p></div></li>
      <li><span class="d-n">3</span><div>
        <p><b class="t-r">dead</b> 2 writes dead-lettered · NILEBANK · 401 token expired ×5</p>
        <p class="d-keys"><span><kbd>r</kbd> re-run both</span><span><kbd>o</kbd> open jobs</span></p></div></li>
      <li><span class="d-n">4</span><div>
        <p><b class="t-v">unparsed</b> FASTPAY 08:47 · no rule, LLM found no amount</p>
        <p class="d-keys"><span><kbd>w</kbd> write rule</span><span><kbd>n</kbd> not a transaction</span></p></div></li>
    </ol>
    <h2>sms tail</h2>
    <table class="d-tail"><tbody>@@DROWS@@</tbody></table>
  </main>
  <footer class="d-status"><a class="on" href="#">needs you</a><a href="#">sms</a><a href="#">rules</a><a href="#">settings</a><span class="sp"></span><span class="keys">g n · g s · g r · g ,</span><span>synthetic demo data</span></footer>
</div>
</section>

<!-- ================= E · Register ================= -->
<section class="variant ve" data-key="register" data-name="Register"
 data-cap="Table-first: exceptions are flagged rows pinned above the stream, resolved by expanding the row or batch-selecting. Light: dense tabular data reads best dark-on-white.">
<div class="e-app">
  <header class="e-top"><div class="e-brand">Securo SMS</div>
    <nav class="e-tabs"><a class="on" href="#">SMS</a><a href="#">SMS rules</a><a href="#">Settings</a></nav>
    <span class="e-syn">Synthetic demo data</span></header>
  <div class="e-bar"><h1>SMS</h1>
    <div class="e-chips"><button type="button" aria-pressed="true">All</button><button type="button" aria-pressed="false">Written</button><button type="button" aria-pressed="false">Duplicates</button></div>
    <label class="e-search">⟦i:search⟧<input placeholder="Sender, payee or amount" aria-label="Search SMS"></label></div>
  <div class="e-batch"><span>2 selected</span><button type="button">⟦i:refresh⟧Re-run selected</button><span class="m">Will fail until the token is rotated.</span></div>
  <div class="e-scroll">
    <table class="e-t">
      <thead><tr><th><input type="checkbox" aria-label="Select all"></th><th class="hide">Time</th><th>Sender</th><th>Payee</th><th class="amt">EGP</th><th class="hide hide2">Parsed by</th><th class="hide3">Securo</th><th></th></tr></thead>
      <tbody>
        <tr class="e-grp"><th colspan="8">Needs you<span>4 flagged, pinned to the top</span></th></tr>
        <tr class="f"><td></td><td class="t hide">08:02</td><td>System</td><td colspan="2">Securo token expired</td><td class="hide hide2"></td><td class="hide3"><span class="e-st sys">Writes paused</span></td>
          <td><div class="e-tok"><input type="password" placeholder="New token" aria-label="New Securo token"><button type="button" class="e-act pri">Rotate</button></div></td></tr>
        <tr class="f"><td><input type="checkbox" aria-label="Select" checked disabled></td><td class="t hide">09:41</td><td>MERIDIAN</td><td>KAFR GROCERS</td><td class="amt">−1,284.50</td><td class="by hide hide2">LLM</td><td class="hide3"><span class="e-st q">Rule suggested</span></td><td><button type="button" class="e-act">⟦i:chevl⟧Close</button></td></tr>
        <tr class="e-exp"><td colspan="8"><div class="e-exp-in">
          <div><h3>SMS</h3><p class="sms">⟦S⟧</p><h3>Proposed SMS rule · meridian-card-charge-v2</h3><pre>⟦R⟧</pre></div>
          <div><h3>Transaction template</h3>
            <dl class="e-kv"><dt>Account</dt><dd>Meridian Visa</dd><dt>Type</dt><dd>Debit</dd><dt>Amount</dt><dd class="amt">EGP 1,284.50</dd><dt>Payee</dt><dd>KAFR GROCERS</dd></dl>
            <p class="note">Matches 3 earlier LLM-parsed SMS. Approving moves them to this rule for traceability.</p>
            <div class="row"><button type="button" class="e-act pri">⟦i:check⟧Approve rule</button><button type="button" class="e-act">⟦i:edit⟧Edit</button><button type="button" class="e-act ghost">⟦i:x⟧Reject</button></div></div>
        </div></td></tr>
        <tr class="f chk"><td><input type="checkbox" aria-label="Select" checked></td><td class="t hide">09:12</td><td>NILEBANK</td><td>ORCHID LABS payroll</td><td class="amt">+12,000.00</td><td class="by hide hide2">nilebank-credit</td><td class="hide3"><span class="e-st d">Dead-lettered</span></td><td><button type="button" class="e-act">⟦i:refresh⟧Re-run</button></td></tr>
        <tr class="f chk"><td><input type="checkbox" aria-label="Select" checked></td><td class="t hide">08:30</td><td>NILEBANK</td><td>TRAMWAY TOP-UP</td><td class="amt">−340.00</td><td class="by hide hide2">nilebank-debit</td><td class="hide3"><span class="e-st d">Dead-lettered</span></td><td><button type="button" class="e-act">⟦i:refresh⟧Re-run</button></td></tr>
        <tr class="f"><td><input type="checkbox" aria-label="Select"></td><td class="t hide">08:47</td><td>FASTPAY</td><td>—</td><td class="amt">—</td><td class="by hide hide2">—</td><td class="hide3"><span class="e-st u">Unparsed SMS</span></td><td><button type="button" class="e-act">⟦i:braces⟧Write rule</button></td></tr>
        <tr class="e-grp"><th colspan="8">Stream<span>everything else, newest first</span></th></tr>
        @@EROWS@@
      </tbody>
    </table>
  </div>
</div>
</section>

<!-- ================= F · Pipeline ================= -->
<section class="variant vf" data-key="pipeline" data-name="Pipeline"
 data-cap="Board of pipeline stages: each exception sits in the column where it stalled, so the column says what kind of fix it needs. Dark: a calm status board left open on a second screen.">
<div class="f-app">
  <header class="f-top"><div class="f-crumb"><b>Securo SMS</b><span>/</span><em style="font-style:normal">Board</em></div>
    <nav class="f-nav"><a class="on" href="#">Board</a><a href="#">SMS</a><a href="#">SMS rules</a><a href="#">Settings</a></nav></header>
  <div class="f-sum"><h1>4 things stopped in the pipeline today</h1><span>Everything else went through.</span><span class="syn">Synthetic demo data</span></div>
  <div class="f-board">
    <section class="f-col"><h2>⟦i:msg⟧Received<span>8</span></h2>
      <ul class="f-rcv f-cards">@@FROWS@@</ul></section>

    <section class="f-col stall"><h2>⟦i:spark⟧Parsed<span>6 of 7</span></h2>
      <div class="f-cards">
        <article class="f-card"><h3>⟦i:help⟧Unparsed SMS · FASTPAY</h3>
          <p class="sms">⟦U⟧</p><p>No rule matched. The LLM found no amount.</p>
          <div class="f-gate"><button type="button" class="f-btn">⟦i:braces⟧Write rule</button><button type="button" class="f-btn">Not a transaction</button></div></article>
        <p style="color:var(--mut);padding:0 .25rem">5 by SMS rules, 1 by the LLM, 1 Duplicate skipped.</p>
      </div></section>

    <section class="f-col stall"><h2>⟦i:braces⟧Rule approval<span>1</span></h2>
      <div class="f-cards">
        <article class="f-card"><h3>⟦i:spark⟧MERIDIAN format variation</h3>
          <p class="sms">⟦S⟧</p>
          <pre>⟦R⟧</pre>
          <dl class="f-kv"><dt>Account</dt><dd>Meridian Visa · Debit</dd><dt>Amount</dt><dd class="amt">EGP 1,284.50</dd><dt>Payee</dt><dd>KAFR GROCERS</dd><dt>History</dt><dd>3 earlier SMS match</dd></dl>
          <div class="f-gate"><button type="button" class="f-btn pri">⟦i:check⟧Approve rule ⟦i:arrow⟧</button><button type="button" class="f-btn">⟦i:edit⟧Edit</button><button type="button" class="f-btn ghost">⟦i:x⟧Reject</button></div></article>
      </div></section>

    <section class="f-col stall"><h2>⟦i:send⟧Securo<span>3 of 6</span></h2>
      <div class="f-cards">
        <div class="f-block"><h3>⟦i:key⟧Token expired 08:02</h3><p>Every write after 08:02 waits here.</p>
          <input type="password" placeholder="Paste new token" aria-label="New Securo token"><button type="button" class="f-btn pri">⟦i:key⟧Rotate token</button></div>
        <article class="f-card"><div class="f-dl"><span>NILEBANK · ORCHID LABS</span><span class="amt pos">+12,000.00</span></div><p>Dead-lettered · 401 ×5</p><div class="f-gate"><button type="button" class="f-btn">⟦i:refresh⟧Re-run</button></div></article>
        <article class="f-card"><div class="f-dl"><span>NILEBANK · TRAMWAY</span><span class="amt">−340.00</span></div><p>Dead-lettered · 401 ×5</p><div class="f-gate"><button type="button" class="f-btn">⟦i:refresh⟧Re-run</button></div></article>
        <article class="f-card"><div class="f-dl"><span>MERIDIAN · KAFR GROCERS</span><span class="amt">−1,284.50</span></div><p>Queued behind the token</p><div class="f-gate"><button type="button" class="f-btn" disabled>⟦i:clock⟧Waiting</button></div></article>
      </div>
      <p class="f-done">⟦i:check⟧3 written today · SX-4469 to SX-4471</p></section>
  </div>
</div>
</section>

</div>

<div class="switch" role="group" aria-label="Design switcher">
  <button type="button" class="nav" id="prev" aria-label="Previous design">⟦i:chevl⟧</button>
  <span class="lbl" id="lbl" aria-live="polite"></span>
  <button type="button" class="nav" id="next" aria-label="Next design">⟦i:chevr⟧</button>
  <button type="button" class="use" id="use">⟦i:check⟧Use this design</button>
</div>
"""

JS = r"""
// Variant switcher: the only script in this prototype.
const vs = [...document.querySelectorAll('.variant')];
const lbl = document.getElementById('lbl'), cap = document.getElementById('cap'), use = document.getElementById('use');
let cur = 0, sent = false;

// Show one variant and update the caption and switcher label.
function show(n) {
  cur = (n + vs.length) % vs.length;
  vs.forEach((v, k) => v.classList.toggle('on', k === cur));
  const v = vs[cur];
  lbl.textContent = (cur + 1) + '/' + vs.length + ' · ' + v.dataset.name;
  cap.innerHTML = '<b>' + v.dataset.name + '</b> — ' + v.dataset.cap;
}

document.getElementById('prev').onclick = () => show(cur - 1);
document.getElementById('next').onclick = () => show(cur + 1);

// Arrow keys cycle variants, except while typing in a field.
document.addEventListener('keydown', e => {
  if (e.target.closest && e.target.closest('input,textarea,select,[contenteditable]')) return;
  if (e.key === 'ArrowLeft') { show(cur - 1); e.preventDefault(); }
  if (e.key === 'ArrowRight') { show(cur + 1); e.preventDefault(); }
});

// Send the chosen variant back to the chat, then lock the button.
use.onclick = () => {
  if (sent || !window.openchamber) return;
  sent = true;
  const v = vs[cur];
  Promise.resolve(window.openchamber.submit({ variant: v.dataset.key }, 'Chose ' + v.dataset.name))
    .then(() => { use.disabled = true; use.lastChild.textContent = 'Sent: ' + v.dataset.name; })
    .catch(() => { sent = false; });
};

// On reload, reopen the variant that was already chosen.
const prior = window.openchamber && window.openchamber.answer;
const idx = prior && prior.variant ? vs.findIndex(v => v.dataset.key === prior.variant) : -1;
show(idx >= 0 ? idx : 0);
if (idx >= 0) { sent = true; use.disabled = true; use.lastChild.textContent = 'Sent: ' + vs[idx].dataset.name; }
"""


def icon(m):
    return f'<svg class="i" aria-hidden="true"><use href="#i-{m.group(1)}"/></svg>'


sprite = "".join(f'<symbol id="i-{k}" viewBox="0 0 24 24">{v}</symbol>' for k, v in ICONS.items())
body = (BODY.replace("@@SPRITE@@", sprite)
        .replace("@@AROWS@@", rows(a_row)).replace("@@BROWS@@", rows(b_row))
        .replace("@@CROWS@@", rows(c_row)).replace("@@DROWS@@", rows(d_row))
        .replace("@@EROWS@@", rows(e_row)).replace("@@FROWS@@", rows(f_row))
        .replace("⟦R⟧", R).replace("⟦S⟧", S).replace("⟦U⟧", U))
body = re.sub(r"⟦i:(\w+)⟧", icon, body)
assert "⟦" not in body and "@@" not in body

html = f"""<!DOCTYPE html>
<!--
  THROWAWAY PROTOTYPE — securo-sms-parser frontend design candidates.
  Not production code. Six structurally different full-app variants for one decision.
  All data is SYNTHETIC: senders (MERIDIAN, NILEBANK, FASTPAY), payees, amounts and refs are fictional.
  Only the variant switcher uses JS; every design is buildable as Jinja2 + HTMX + CSS.
-->
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Securo SMS — design candidates (prototype)</title>
<style>{CSS}</style></head>
<body>{body}
<script>{JS}</script>
</body></html>
"""
open(OUT, "w").write(html)
print(len(html))
