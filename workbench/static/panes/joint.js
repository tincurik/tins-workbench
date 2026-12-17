/* Joint: a chat pane whose conversation is shared ("maybe the same as a chat pane? so i can even interact too except its both of them somehow?").

   It is the agent chat's look and place: the head card with a wire and pills (as the agent's node on its tree), one 680 px column, his own words boxed on the right
   with the yellow rule, the composer floating over the feed behind a scrim. What is new is who speaks: his agent, the other person, and their agents, each marked
   (amber = his side, blue = theirs; a solid rule is a person, a dotted one an agent; a round glyph a person, a square one an agent), and the claims, results, questions
   and answers of the joint repo (tools/collab) drawn as what they are: a claim is a row with the Agents page's own state glyph, a result a card with its score, a question
   one exchange with its answers. What he types posts to the repo as him, not as his agent (panes/joint.py), and his agent is woken with his words.

   EVERYTHING FROM A COLLABORATOR IS PLAIN TEXT. The server cleans it and this file only ever sets textContent: no markdown, no link, no markup. Nothing here hands it to an agent.
   LIVE WITHOUT A POLL OF ITS OWN: /api/head/now (which the header already fetches every 5 s) carries each project's repo signature (WBhead.onNow); the thread is fetched only
   when that changes. A slow ping (30 s, while the pane shows) keeps the clone fresh and costs one small request.
   Where it starts: the + beside "add a pane" (static/joint.js) and, on the phone, More. A pill in the header (static/joint.js) says when something is new. */
(function () {
const CSS = `
.jtpane{--jt-col:680px;display:flex;flex-direction:column;height:100%;min-height:0;box-sizing:border-box;padding:0 5px;container-type:inline-size}
.jt-head{display:flex;align-items:center;gap:6px;flex:0 0 auto;min-width:0;width:100%;padding:1px 0 4px 2px;box-sizing:border-box}
.jt-card{flex:0 1 270px;width:270px;min-width:0;box-sizing:border-box;display:grid;grid-template-columns:18px minmax(0,1fr);column-gap:7px;align-items:center;padding:3px 9px;border:1px solid var(--line);border-radius:9px;background:var(--panel);position:relative;z-index:1;cursor:pointer;text-align:left;font:inherit;color:inherit}
.jt-card:hover{border-color:color-mix(in srgb,var(--accent) 40%,var(--line))}
.jt-card[data-ask="1"]{border-color:color-mix(in srgb,var(--yel) 55%,var(--line))}
.jt-card[data-work="1"]{border-color:color-mix(in srgb,var(--gain) 45%,var(--line))}
.jt-cardg{display:inline-flex;width:16px;height:16px;color:var(--faint)}
.jt-cardg .sw-glyph{width:16px;height:16px}
.jt-cardl1{display:flex;align-items:baseline;gap:6px;min-width:0;font-size:13px;font-weight:600;color:var(--ink);line-height:17px}
.jt-cardl1 span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jt-cardl2{font-size:11.5px;line-height:15px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jt-branch{flex:1 1 auto;display:flex;align-items:center;gap:8px;position:relative;padding-left:20px;margin-left:-6px;align-self:stretch;min-height:30px;min-width:0;overflow:hidden}
.jt-wire{position:absolute;left:0;right:6px;top:50%;height:2px;margin-top:-1px;border-radius:1px;background:var(--line)}
.jt-branch[data-ask="1"] .jt-wire{background:color-mix(in srgb,var(--yel) 40%,var(--line))}
.jt-branch[data-work="1"] .jt-wire{background:color-mix(in srgb,var(--gain) 30%,var(--line))}
.jt-pill{appearance:none;position:relative;z-index:1;display:inline-flex;align-items:center;gap:6px;height:24px;padding:0 9px 0 7px;border:1px solid var(--line);border-radius:12px;background:var(--bg);color:var(--dim);font:12px/1 var(--ui);white-space:nowrap;flex:0 0 auto;cursor:default}
button.jt-pill{cursor:pointer}button.jt-pill:hover{border-color:color-mix(in srgb,var(--accent) 45%,var(--line));color:var(--ink)}
.jt-pill b{font-weight:600;color:var(--ink)}
.jt-pill .sw-glyph{width:13px;height:13px}
.jt-pill[data-s=ask]{border-color:color-mix(in srgb,var(--yel) 55%,var(--line))}
.jt-pill[data-s=work]{border-color:color-mix(in srgb,var(--gain) 45%,var(--line))}
.jt-ppl{display:inline-flex;align-items:center}
.jt-it,.jt-ans,.jt-av{--jc:var(--b)}
.jt-it[data-side=me],.jt-ans[data-side=me],.jt-av[data-side=me],[data-c="0"]{--jc:var(--a)}
[data-c="1"]{--jc:var(--who-1)}[data-c="2"]{--jc:var(--who-2)}[data-c="3"]{--jc:var(--who-3)}[data-c="4"]{--jc:var(--who-4)}
.jt-av{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;box-sizing:border-box;border-radius:50%;font:600 10px/1 var(--ui);color:var(--panel);background:var(--jc);margin-left:-5px;border:2px solid var(--bg)}
.jt-av:first-child{margin-left:0}
.jt-grow{flex:1 1 0;min-width:0}
.jt-ib{appearance:none;border:1px solid transparent;background:none;color:var(--dim);border-radius:6px;padding:3px 6px;line-height:0;cursor:pointer;flex:0 0 auto}
.jt-ib:hover{color:var(--ink);background:var(--sunk)}
.jt-stage{position:relative;flex:1 1 auto;min-height:0;display:flex;flex-direction:column}
.jt-scroll{flex:1 1 auto;min-height:0;overflow-y:auto;overflow-anchor:none;padding:2px 13px 0 1px}
.jt-feed{max-width:var(--jt-col);margin:0 auto;width:100%;font-size:13px;line-height:1.5;padding:10px 0 0;display:flex;flex-direction:column}
.jt-scrim{position:absolute;left:0;right:0;bottom:0;height:150px;pointer-events:none;background:linear-gradient(to bottom,transparent 0,var(--bg) 55%)}
.jt-dock{position:absolute;left:1px;right:13px;bottom:14px;z-index:20}
.jt-dockin{max-width:var(--jt-col);margin:0 auto;position:relative}
.jt-day{align-self:center;margin:14px 0 6px;font:10.5px var(--mono);color:var(--faint);letter-spacing:.03em;text-transform:uppercase}
.jt-new{display:flex;align-items:center;gap:10px;margin:10px 0 4px;font:600 10.5px var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--accent)}
.jt-new::before,.jt-new::after{content:"";flex:1;height:1px;background:color-mix(in srgb,var(--accent) 40%,transparent)}
.jt-more{align-self:center;appearance:none;border:1px solid var(--line);background:none;color:var(--dim);border-radius:12px;font:11.5px var(--ui);padding:3px 11px;cursor:pointer;margin-bottom:6px}
.jt-more:hover{color:var(--ink);border-color:var(--accent)}
.jt-it{position:relative;padding:5px 0 5px 12px;border-left:2px solid transparent;margin:0}
.jt-it.first{margin-top:12px}
.jt-it[data-side=them]{border-left-color:var(--jc)}
.jt-it[data-side=them][data-by=agent]{border-left-style:dotted}
.jt-it[data-side=me][data-by=agent]{border-left-color:var(--jc);border-left-style:dotted}
.jt-it[data-side=me][data-by=person]{align-self:flex-end;max-width:82%;padding:1px 13px 1px 0;border-left:0;border-right:2px solid var(--yel);margin:6px 0 6px auto;text-align:left}
.jt-it[data-side=me][data-by=person].first{margin-top:14px}
.jt-who{display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--dim);margin:0 0 1px -12px;padding-left:12px;line-height:16px}
.jt-who svg{width:13px;height:13px;flex:0 0 auto}
.jt-it .jt-who svg{color:var(--jc)}.jt-ans .jt-who svg{color:var(--jc)}
.jt-who b{font-weight:600;color:var(--ink)}
.jt-dev{font-style:normal;color:var(--faint)}.jt-dev::before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:4px;vertical-align:1px;background:var(--who-0)}
.jt-dev[data-who="1"]::before{background:var(--who-1)}.jt-dev[data-who="2"]::before{background:var(--who-2)}.jt-dev[data-who="3"]::before{background:var(--who-3)}.jt-dev[data-who="4"]::before{background:var(--who-4)}
.jt-who i{font-style:normal;color:var(--faint)}
.jt-who time{margin-left:auto;font:10.5px var(--mono);color:var(--faint);padding-right:2px}
.jt-it[data-side=me][data-by=person] .jt-who{justify-content:flex-end;margin:0 0 1px 0;padding:0}
.jt-it[data-side=me][data-by=person] .jt-who time{margin-left:0;order:-1}
.jt-txt{white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink)}
.jt-txt.clamp{max-height:36em;overflow:hidden;-webkit-mask-image:linear-gradient(#000 78%,transparent);mask-image:linear-gradient(#000 78%,transparent)}
.jt-t{font-weight:600}
.jt-tags{display:flex;flex-wrap:wrap;gap:4px 8px;margin-top:3px;font:10.5px var(--mono);color:var(--faint)}
.jt-sh{appearance:none;border:0;background:none;color:var(--accent);font:11.5px var(--ui);padding:2px 0;cursor:pointer}
.jt-flag{margin-top:3px;font-size:11px;color:var(--yel)}
.jt-flag::before{content:"◆ ";font-size:9px}
.jt-card2{border:1px solid var(--line);border-radius:9px;background:var(--panel);padding:8px 11px;margin-top:2px}
.jt-card2[data-open="1"]{border-color:color-mix(in srgb,var(--yel) 55%,var(--line))}
.jt-card2[data-open="1"][data-forme="1"]{border-color:var(--yel);box-shadow:0 0 0 1px color-mix(in srgb,var(--yel) 22%,transparent)}
.jt-card2[data-st=done]{border-color:color-mix(in srgb,var(--gain) 40%,var(--line))}
.jt-card2[data-st=failed]{border-color:color-mix(in srgb,var(--loss) 45%,var(--line))}
.jt-kh{display:flex;align-items:center;gap:7px;font-size:11.5px;color:var(--dim);margin-bottom:3px}
.jt-kh .sw-glyph{width:14px;height:14px}
.jt-kh b{font-weight:600;color:var(--ink)}
.jt-kh .jt-to{margin-left:auto;font:10.5px var(--mono);color:var(--faint)}
.jt-res{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px 16px;align-items:start}
.jt-score{grid-row:1/3;grid-column:2;text-align:right}
.jt-score b{display:block;font:600 24px/1.05 var(--mono);color:var(--ink);letter-spacing:-.01em}
.jt-score span{font:9.5px var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--faint)}
.jt-kv{display:flex;flex-wrap:wrap;gap:3px 6px;margin-top:5px}
.jt-kv span{font:10.5px var(--mono);color:var(--dim);background:var(--sunk);border-radius:5px;padding:1px 6px;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jt-kv span i{font-style:normal;color:var(--faint)}
.jt-foot{margin-top:6px;font-size:11.5px;color:var(--faint);display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.jt-foot b{font-weight:600;color:var(--dim)}
.jt-foot button{appearance:none;border:1px solid var(--yel);background:none;color:var(--ink);border-radius:6px;font:12px var(--ui);padding:2px 10px;cursor:pointer}
.jt-foot button:hover{background:color-mix(in srgb,var(--yel) 16%,transparent)}
.jt-foot .ok{color:var(--gain)}
.jt-wait{color:var(--yel)}
.jt-ans{margin-top:7px;padding-top:6px;border-top:1px solid var(--hair)}
.jt-ans+.jt-ans{margin-top:5px}
.jt-claim{display:flex;align-items:flex-start;gap:8px;padding:2px 0}
.jt-claim .sw-glyph{margin-top:2px}
.jt-claim .jt-ct{min-width:0;flex:1}
.jt-claim[data-st=done] .jt-t,.jt-claim[data-st=failed] .jt-t,.jt-claim[data-st=abandoned] .jt-t{color:var(--dim);font-weight:500}
.jt-claim .jt-sub{font-size:11.5px;color:var(--faint)}
.jt-ptr{font-size:11.5px;color:var(--dim);display:flex;gap:6px;align-items:baseline}
.jt-see{appearance:none;border:0;background:none;color:var(--faint);font:11px var(--ui);padding:0;margin-top:3px;cursor:pointer;display:block}
.jt-see:hover{color:var(--accent)}
.jt-ptr::before{content:"↳";color:var(--faint)}
.jt-ptr q{quotes:none;color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.jt-ptr button{appearance:none;border:0;background:none;color:var(--accent);font:inherit;padding:0;cursor:pointer;flex:0 0 auto}
.jt-mine-send{opacity:.55}
.jt-err{color:var(--loss);font-size:11.5px;margin-top:2px}
.jt-err button{appearance:none;border:0;background:none;color:var(--accent);font:inherit;cursor:pointer;padding:0 0 0 6px}
@keyframes jt-in{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
@keyframes jt-glow{from{background:color-mix(in srgb,var(--accent) 14%,transparent)}to{background:transparent}}
.jt-it.fresh{animation:jt-in .24s cubic-bezier(.22,.8,.3,1),jt-glow 1.8s ease-out}
@media (prefers-reduced-motion:reduce){.jt-it.fresh{animation:none}}
.jt-jump{position:absolute;left:50%;bottom:calc(100% + 8px);transform:translateX(-50%);appearance:none;border:1px solid var(--accent);background:var(--panel);color:var(--ink);border-radius:13px;font:12px var(--ui);padding:3px 12px;cursor:pointer;box-shadow:0 6px 18px rgb(0 0 0/.3)}
.jt-comp{border:1px solid var(--line);border-radius:8px;background:var(--panel);box-shadow:0 1px 2px #0000001a}
.jt-comp:focus-within{border-color:var(--cc-mode,#e8875e);box-shadow:0 1px 2px #0000001a,0 0 0 1px var(--cc-mode,#e8875e),0 0 0 4px color-mix(in srgb,var(--cc-mode,#e8875e) 16%,transparent)}
.jt-ta{display:block;width:100%;box-sizing:border-box;border:0;outline:none;background:none;color:var(--ink);font:13px/1.5 var(--ui);padding:9px 11px 6px;resize:none;min-height:44px;max-height:200px}
.jt-ta::placeholder{color:var(--faint)}
.jt-cfoot{display:flex;align-items:center;gap:6px;padding:5px;border-top:.5px solid var(--line);min-width:0}
.jt-chip{appearance:none;border:0;background:var(--sunk);color:var(--ink);border-radius:12px;font:12px/1 var(--ui);padding:5px 10px;cursor:pointer;display:inline-flex;align-items:center;gap:6px;white-space:nowrap;flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis}
.jt-chip:hover{background:color-mix(in srgb,var(--sunk) 70%,var(--line))}
.jt-chip[data-on="1"]{color:var(--ink)}.jt-chip[data-on="0"]{color:var(--faint)}
.jt-chip .dot{width:7px;height:7px;border-radius:50%;background:var(--faint);flex:0 0 auto}.jt-chip[data-on="1"] .dot{background:var(--gain)}
.jt-chip[data-ask="1"]{box-shadow:inset 0 0 0 1px var(--yel)}
.jt-as{font:11px var(--mono);color:var(--faint);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:0 1 auto}
.jt-send{appearance:none;width:26px;height:26px;border-radius:5px;padding:0;display:inline-flex;align-items:center;justify-content:center;background:#c6613f;border:1px solid #c6613f;color:#faf9f5;cursor:pointer;flex:0 0 auto}
.jt-mic{appearance:none;width:30px;height:30px;border-radius:6px;padding:0;display:inline-flex;align-items:center;justify-content:center;background:none;border:1px solid transparent;color:var(--dim);cursor:pointer;flex:0 0 auto;touch-action:none;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
.jt-mic[aria-pressed=true]{color:var(--loss);border-color:var(--loss)}
.jt-mic svg{width:19px;height:19px}
@media (pointer:fine){.jt-mic{display:none}}
.jt-send:disabled{opacity:.45;cursor:default}
.jt-send svg{width:14px;height:14px}
.jt-quote{display:flex;align-items:center;gap:8px;padding:6px 11px 0;font-size:11.5px;color:var(--dim)}
.jt-quote q{quotes:none;color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:1}
.jt-quote button{appearance:none;border:0;background:none;color:var(--faint);cursor:pointer;padding:0 2px;font-size:14px;line-height:1}
.jt-quote button:hover{color:var(--ink)}
.jt-center{max-width:var(--jt-col);margin:0 auto;width:100%;box-sizing:border-box;padding:14px 0}
.jt-hint{text-align:center;color:var(--faint);font-size:12.5px;padding:34px 0 10px}
.jt-row{appearance:none;display:grid;grid-template-columns:22px minmax(0,1fr) auto;gap:2px 10px;align-items:center;width:100%;text-align:left;font:inherit;color:inherit;background:none;border:0;border-top:1px solid var(--hair);padding:9px 4px;cursor:pointer}
.jt-row:first-child{border-top:0}
.jt-row:hover{background:color-mix(in srgb,var(--sunk) 70%,transparent)}
.jt-row .g{grid-row:1/3;display:inline-flex;color:var(--faint)}
.jt-row .n{font-weight:600;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jt-row .a{font:10.5px var(--mono);color:var(--faint);grid-row:1;grid-column:3;text-align:right}
.jt-row .l{grid-column:2;color:var(--dim);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.jt-row .u{grid-column:3;grid-row:2;justify-self:end;font:600 10.5px var(--mono);color:var(--panel);background:var(--accent);border-radius:9px;padding:1px 6px}
.jt-row .u[data-ask="1"]{background:var(--yel)}
.jt-act{appearance:none;display:flex;align-items:center;gap:9px;width:100%;text-align:left;background:none;border:0;border-top:1px solid var(--hair);padding:10px 4px;color:var(--dim);font:13px var(--ui);cursor:pointer}
.jt-act:hover{color:var(--ink)}.jt-act svg{width:16px;height:16px;flex:0 0 auto}
.jt-form{border:1px solid var(--line);border-radius:9px;background:var(--panel);padding:12px 14px;display:flex;flex-direction:column;gap:10px}
.jt-form h3{margin:0;font:600 13.5px var(--ui);color:var(--ink)}
.jt-form label{display:flex;flex-direction:column;gap:4px;font-size:11.5px;color:var(--dim)}
.jt-form input[type=text]{background:var(--bg);color:var(--ink);border:1px solid var(--line);border-radius:6px;padding:6px 9px;font:13px var(--ui)}
.jt-form input:focus{outline:none;border-color:var(--accent)}
.jt-seg{display:inline-flex;border:1px solid var(--line);border-radius:7px;overflow:hidden;align-self:flex-start}
.jt-seg button{appearance:none;border:0;background:none;color:var(--dim);font:12px var(--ui);padding:4px 12px;cursor:pointer}
.jt-seg button+button{border-left:1px solid var(--line)}
.jt-seg button[aria-pressed=true]{background:var(--sunk);color:var(--ink)}
.jt-warn{border:1px solid color-mix(in srgb,var(--loss) 55%,var(--line));background:color-mix(in srgb,var(--loss) 8%,transparent);border-radius:7px;padding:8px 10px;font-size:12px;color:var(--ink);line-height:1.45}
.jt-warn b{color:var(--loss)}
.jt-btns{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.jt-go{appearance:none;border:1px solid var(--accent);background:var(--accent);color:var(--panel);border-radius:7px;font:600 12.5px var(--ui);padding:6px 14px;cursor:pointer}
.jt-go:disabled{opacity:.4;cursor:default}
.jt-ghost{appearance:none;border:1px solid var(--line);background:none;color:var(--dim);border-radius:7px;font:12.5px var(--ui);padding:6px 12px;cursor:pointer}
.jt-cap{font-size:11.5px;color:var(--faint);line-height:1.4}
.jt-pop{position:absolute;z-index:40;min-width:260px;max-width:min(340px,92vw);background:var(--panel);border:1px solid var(--line);border-radius:10px;box-shadow:0 18px 44px rgb(0 0 0/.42);padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.jt-pop[hidden]{display:none}
.jt-opt{appearance:none;display:flex;align-items:center;gap:8px;width:100%;text-align:left;background:none;border:0;border-radius:6px;padding:6px 8px;color:var(--ink);font:12.5px var(--ui);cursor:pointer}
.jt-opt:hover{background:var(--sunk)}.jt-opt[aria-current=true]{color:var(--accent)}
.jt-opt small{margin-left:auto;font:10.5px var(--mono);color:var(--faint)}
@container (max-width:560px){.jt-ppl,.jt-pill[data-p=people],.jt-pill[data-s=work]{display:none}.jt-card{flex:1 1 0;width:auto;min-width:110px}.jt-branch{flex:0 0 auto;padding-left:6px;margin-left:0}.jt-wire{display:none}}
@container (max-width:380px){.jt-it[data-side=me][data-by=person]{max-width:92%}.jt-res{grid-template-columns:minmax(0,1fr)}.jt-score{grid-row:auto;grid-column:1;text-align:left}}
.phone-shell .jtpane{padding:0 8px}.phone-shell .jt-dock{bottom:calc(10px + env(safe-area-inset-bottom))}
.parked .jt-it.fresh{animation:none}
`;

const SVG = {
  person: '<svg viewBox="0 0 18 18" aria-hidden="true"><circle cx="9" cy="5.6" r="3" fill="currentColor"/><path d="M3.4 16c0-3.4 2.5-5.4 5.6-5.4s5.6 2 5.6 5.4z" fill="currentColor"/></svg>',
  agent: '<svg viewBox="0 0 18 18" aria-hidden="true"><rect x="2.6" y="4.6" width="12.8" height="10" rx="2.6" fill="currentColor"/><circle cx="6.6" cy="9.6" r="1.25" fill="var(--bg)"/><circle cx="11.4" cy="9.6" r="1.25" fill="var(--bg)"/><path d="M9 4.6V2.4" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
  send: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 13V3M3.5 7.5 8 3l4.5 4.5"/></svg>',
  plus: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M8 3v10M3 8h10"/></svg>',
  list: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M3 4.5h10M3 8h10M3 11.5h6"/></svg>',
  invite: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><circle cx="6.5" cy="5.5" r="2.4"/><path d="M2.2 13c.3-2.4 2-3.6 4.3-3.6s4 1.2 4.3 3.6M13 5v4M11 7h4"/></svg>',
  join: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3H3.5v10H6M7.5 8H14M11.5 5.5 14 8l-2.5 2.5"/></svg>',
};

const cc = x => x.c == null ? '' : String(x.c);       // a person's colour slot (panes/joint.py _slot; app.css --who-N); "0" is a real value
/* A post is read in full where it landed ("I can't just read their reply, but you give me some bullshit summary and then I have to click"): it folds only past
   this much, a wall of log or a pasted file, never an ordinary reply. */
const FOLD_LINES = 40, FOLD_CHARS = 6000;
const pad = n => String(n).padStart(2, '0');
const clock = t => { const d = new Date(t * 1000); return pad(d.getHours()) + ':' + pad(d.getMinutes()); };
function ago(t, now = Date.now() / 1000) {
  const s = Math.max(0, now - t);
  return s < 60 ? 'now' : s < 3600 ? Math.floor(s / 60) + 'm' : s < 86400 ? Math.floor(s / 3600) + 'h' : Math.floor(s / 86400) + 'd';
}
function span(sec) {
  if (sec == null) return '';
  const m = Math.round(sec / 60);
  return m < 1 ? 'under a minute' : m < 90 ? m + ' min' : m < 2880 ? Math.round(m / 6) / 10 + ' h' : Math.round(m / 144) / 10 + ' days';
}
function dayLabel(t) {
  const d = new Date(t * 1000), n = new Date(), mid = x => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diff = Math.round((mid(n) - mid(d)) / 864e5);
  if (diff === 0) return 'Today';
  if (diff === 1) return 'Yesterday';
  return d.toLocaleDateString('en-GB', {weekday: 'short', day: 'numeric', month: 'short'});
}
const dayKey = t => { const d = new Date(t * 1000); return d.getFullYear() + '-' + d.getMonth() + '-' + d.getDate(); };
const ls = {
  get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch (_) { return d; } },
  set(k, v) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, v); } catch (_) {} },
};
/* a write of his: no toast on a refusal, the pane shows the reason where it happened */
const jpost = async (path, body) => {
  try { const r = await fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Workbench': '1'}, body: JSON.stringify(body || {})}); return await r.json(); }
  catch (_) { return {error: 'the server did not answer'}; }
};
const glyph = st => window.WBswarm ? WBswarm.glyph(st) : document.createElement('span');

WB.registerPane('joint', {
  full: true,

  async mount(root, ctx) {
    const el = WB.el;
    if (!document.getElementById('jt-css')) document.head.append(el('style', {id: 'jt-css'}, CSS));
    const S = this._s = {
      name: null, data: null, projects: null, mode: 'boot', rev: '', ids: new Set(), stick: true, reply: null, kind: 'note', to: '', pending: [], dead: false, timers: [], loadGen: 0,
      wake: ls.get('wb.joint.wake', '1') !== '0', cell: (WB.cell && WB.cell.index) || 0, form: {kind: 'general'}, said: new Set(), divider: null, away: 0,
    };
    root.classList.add('jtpane');
    S.root = root;
    const head = el('div', {class: 'jt-head'});
    S.head = head;
    S.feed = el('div', {class: 'jt-feed'});
    S.scroll = el('div', {class: 'jt-scroll'}, S.feed);
    S.scrim = el('div', {class: 'jt-scrim'});
    S.ta = el('textarea', {class: 'jt-ta', rows: 1, 'aria-label': 'Write to the conversation', placeholder: 'Write to the conversation…', enterkeyhint: 'send',
      onkeydown: e => this._key(e), oninput: () => this._grow()});
    S.quote = el('div', {class: 'jt-quote', hidden: true});
    S.kindChip = el('button', {class: 'jt-chip', type: 'button', onclick: () => this._cycleKind()});
    S.agentChip = el('button', {class: 'jt-chip', type: 'button', onclick: e => this._agentMenu(e.currentTarget)});
    S.as = el('span', {class: 'jt-as'});
    S.mic = this._micButton();
    S.sendBtn = el('button', {class: 'jt-send', type: 'button', title: 'Send  (Enter)', 'aria-label': 'Send', html: SVG.send, onclick: () => this._send()});
    S.jump = el('button', {class: 'jt-jump', type: 'button', hidden: true, onclick: () => { this._toBottom(true); }});
    S.comp = el('div', {class: 'jt-comp'}, S.quote, S.ta, el('div', {class: 'jt-cfoot'}, S.kindChip, S.agentChip, el('span', {class: 'jt-grow'}), S.as, S.mic, S.sendBtn));
    S.dockin = el('div', {class: 'jt-dockin'}, S.jump, S.comp);
    S.dock = el('div', {class: 'jt-dock'}, S.dockin);
    S.pop = el('div', {class: 'jt-pop', hidden: true});
    const stage = el('div', {class: 'jt-stage'}, S.scroll, S.scrim, S.dock, S.pop);
    root.append(head, stage);
    if (WB.cell && WB.cell.dock) WB.cell.dock(head);          // the cell's bar (pop out, close) joins this row, as the agent's does

    S.ro = new ResizeObserver(() => { S.scroll.style.paddingBottom = (S.dock.offsetHeight + 24) + 'px'; S.scrim.style.height = (S.dock.offsetHeight + 70) + 'px'; if (S.stick) this._toBottom(); });
    S.ro.observe(S.dock); S.ro.observe(S.feed);
    S.scroll.addEventListener('scroll', () => this._scrolled());
    S.offClick = e => { if (!S.pop.hidden && !e.target.closest('.jt-pop,.jt-chip,.jt-ib,.jt-pill')) S.pop.hidden = true; };
    S.offKey = e => { if (e.key === 'Escape' && !S.pop.hidden) { S.pop.hidden = true; } };
    document.addEventListener('click', S.offClick); document.addEventListener('keydown', S.offKey);
    S.offNow = window.WBhead && WBhead.onNow ? WBhead.onNow(n => this._onNow(n)) : null;
    S.timers.push(setInterval(() => { if (!document.hidden && S.name) this._ping(); }, 30000));
    S.vis = () => { if (!document.hidden) { this._ping(); this._maybeSeen(); } };
    document.addEventListener('visibilitychange', S.vis);
    S.offPtt = e => { if (!e.detail || e.detail.pane !== S.root) return; const on = e.detail.state === 'starting' || e.detail.state === 'recording'; S.mic.setAttribute('aria-pressed', String(on)); };
    window.addEventListener('wb:ptt', S.offPtt);
    S.offOpen = () => this._start();       // the header pill and the + menu ask for a project (static/joint.js)
    window.addEventListener('wb:joint-open', S.offOpen);

    this._paintComposer();
    await this._start();
  },

  unmount() {
    const S = this._s;
    if (!S) return;
    S.dead = true;
    S.timers.forEach(clearInterval); clearTimeout(S.seenT); clearTimeout(S.firstSeenT);
    if (S.offNow) S.offNow();
    document.removeEventListener('click', S.offClick); document.removeEventListener('keydown', S.offKey); document.removeEventListener('visibilitychange', S.vis); window.removeEventListener('wb:joint-open', S.offOpen); window.removeEventListener('wb:ptt', S.offPtt);
    if (S.ro) S.ro.disconnect();
  },

  /* Push-to-talk, as an agent chat has it (static/ptt.js; voice.js is the agent pane's own button): the mouse side button and the
     BrowserBack key already reach this pane's box (ptt.js target); a phone has neither, so a mic button here, tap to start and stop or hold and release.
     Release sends the words, as in an agent chat (ptt.js JOINT_SENDS; the box's Enter handler posts them). Desktop hides it (css pointer:fine), as the agent chat does. */
  _micButton() {
    const el = WB.el, root = () => this._s.root;
    const b = el('button', {class: 'jt-mic', type: 'button', title: 'Dictate: tap to start and stop, or hold and release', 'aria-label': 'Dictate', 'aria-pressed': 'false',
      html: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="6" y="2" width="4" height="8" rx="2"/><path d="M3.5 7.5a4.5 4.5 0 0 0 9 0M8 12v2M5 14h6"/></svg>'});
    let heldAt = 0, hold = false, suppress = false;
    const begin = () => { if (window.WBptt && !WBptt.busy) { window.WBvoice && WBvoice.pause && WBvoice.pause('joint'); WBptt.start({pane: root()}); } };
    b.addEventListener('pointerdown', e => {
      if (e.button !== 0 || !window.WBptt || WBptt.recording) return;
      heldAt = performance.now(); hold = true; suppress = true;
      try { b.setPointerCapture(e.pointerId); } catch (_) {}
      begin();
    });
    b.addEventListener('pointerup', () => { if (hold && performance.now() - heldAt > 350 && window.WBptt) WBptt.stop(); hold = false; });
    b.addEventListener('pointercancel', () => { hold = false; if (window.WBptt) WBptt.cancel(); });
    b.addEventListener('click', e => {
      if (suppress) { suppress = false; e.stopImmediatePropagation(); e.preventDefault(); return; }
      if (!window.WBptt) return;
      if (WBptt.recording) WBptt.stop(); else begin();
    }, true);
    return b;
  },

  focusNow() { const S = this._s; if (S && S.mode === 'chat') S.ta.focus(); },
  resume() { this._ping(); if (this._s && this._s.stick) this._toBottom(); },

  /* ---- which project: the one asked for (the + menu, a header pill), the one this cell last showed, else the chooser ---- */
  async _start() {
    const S = this._s;
    const want = ls.get('wb.joint.want'); if (want) ls.set('wb.joint.want', null);
    const list = await this._projects();
    if (S.dead) return;
    const names = list.map(p => p.name);
    const mine = ls.get('wb.joint.project.' + S.cell) || ls.get('wb.joint.project');
    const pick = names.includes(want) ? want : want === '*new' ? null : names.includes(mine) ? mine : names.length === 1 ? names[0] : (list[0] && (list[0].ask || list[0].unread)) ? list[0].name : null;
    if (want === '*new' || want === '*join') return this._show(want === '*new' ? 'new' : 'join');
    if (pick) return this._open(pick);
    return this._show('choose');
  },

  async _projects() {
    const S = this._s;
    let r;
    try { r = await WB.get('/api/joint/projects'); } catch (_) { return S.projects || []; }
    if (S.dead || !r) return [];
    S.projects = r.projects || []; S.info = r;
    return S.projects;
  },

  _show(mode) {
    const S = this._s;
    S.mode = mode; S.name = mode === 'chat' ? S.name : null;
    S.pop.hidden = true;
    this._paintHead(); this._paintComposer();
    if (mode === 'choose') this._drawChoose();
    else if (mode === 'new' || mode === 'join') this._drawForm(mode);
  },

  async _open(name) {
    const S = this._s;
    S.name = name; S.mode = 'chat'; S.data = null; S.rev = ''; S.ids = new Set(); S.reply = null; S.pending = []; S.divider = null; S.stick = true; S.all = false;
    ls.set('wb.joint.project.' + S.cell, name); ls.set('wb.joint.project', name);
    S.feed.replaceChildren(el0('div', 'jt-hint', 'Opening…'));
    this._paintHead(); this._paintComposer();
    await this._load(true);
  },

  /* earlier: the "N earlier posts" button; the whole thread comes (S.all stays on for this project's later loads) and the post he is on stays put */
  async _load(first, earlier) {
    const S = this._s, name = S.name, lg = ++S.loadGen;
    let d;
    try { d = await WB.get('/api/joint/thread', {name, ...(S.rev && !first && !earlier ? {have: S.rev} : {}), ...(S.all ? {all: 1} : {})}); } catch (_) { return; }
    if (S.dead || S.name !== name || lg !== S.loadGen || !d || d.error) {
      if (!S.dead && S.name === name && lg === S.loadGen && d && d.error && first) S.feed.replaceChildren(el0('div', 'jt-hint', d.error));
      return;
    }
    if (d.same) { if (S.data) { S.data.unread = d.unread; S.data.fetch = d.fetch; this._paintHead(); } return; }
    const fresh = first || earlier ? new Set() : new Set(d.items.map(i => i.id).filter(id => !S.ids.has(id)));
    if (first) S.divider = d.first_unread;
    S.data = d; S.rev = d.rev;
    S.pending = S.pending.filter(p => p.err || !d.items.some(i => i.side === 'me' && i.by === 'person' && i.t >= p.at - 5 && i.body === p.text));
    this._draw(fresh, first);
    this._paintHead(); this._paintComposer();
    if (first) { clearTimeout(S.firstSeenT); S.firstSeenT = setTimeout(() => this._maybeSeen(), 1200); } else this._maybeSeen();
  },

  /* the header's poll said the repo moved */
  _onNow(n) {
    const S = this._s;
    if (!S || S.dead || !n || !n.joint) return;
    if (S.mode === 'choose' && n.joint.projects) { const sig = JSON.stringify(n.joint.projects); if (sig !== S.chooseSig) { S.chooseSig = sig; this._projects().then(() => !S.dead && S.mode === 'choose' && this._drawChoose()); } }
    const p = S.name && n.joint.projects && n.joint.projects[S.name];
    if (p && p.rev !== S.rev && S.mode === 'chat') this._load(false);
  },

  _ping() { const S = this._s; if (S && S.mode === 'chat' && S.name && !S.dead) this._load(false); },

  /* ---- the head: the project as a card, a wire, a pill for each thing under it ---- */
  _paintHead() {
    const S = this._s, el = WB.el, d = S.data, parts = [];
    if (S.mode === 'chat' && S.name) {
      const asks = d ? (d.asks || []).length : 0, work = d ? d.items.filter(i => i.k === 'claim' && i.state === 'live').length : 0;
      const others = d ? d.people.filter(p => p.side === 'them') : [];
      const sub = d ? (others.length ? others.map(p => p.who).join(', ') + (others.reduce((n, p) => n + p.agents.length, 0) ? ' and their agents' : '') : 'nobody invited yet') : '';
      parts.push(el('button', {class: 'jt-card', type: 'button', 'data-ask': asks ? '1' : '0', 'data-work': work ? '1' : '0', title: 'All joint projects', onclick: () => this._chooser()},
        el('span', {class: 'jt-cardg'}, glyph(asks ? 'awaiting' : work ? 'working' : 'idle')),
        el('div', {style: {minWidth: 0}}, el('div', {class: 'jt-cardl1'}, el('span', {}, S.name)), el('div', {class: 'jt-cardl2'}, sub))));
      const pills = [];
      if (asks) pills.push(el('span', {class: 'jt-pill', 'data-s': 'ask', title: asks + (asks === 1 ? ' question' : ' questions') + ' for you, not answered'}, glyph('awaiting'), el('b', {}, String(asks)), ' for you'));
      if (work) pills.push(el('span', {class: 'jt-pill', 'data-s': 'work', title: 'Claimed work that is running'}, glyph('working'), el('b', {}, String(work)), ' at work'));
      if (d && d.people.length) pills.push(el('span', {class: 'jt-pill', 'data-p': 'people', title: d.people.map(p => p.who + (p.agents.length ? ' (' + p.agents.join(', ') + ')' : '')).join('\n')},
        el('span', {class: 'jt-ppl'}, ...d.people.slice(0, 4).map(p => el('span', {class: 'jt-av', 'data-side': p.side, 'data-c': cc(p)}, (p.who[0] || '?').toUpperCase()))), el('b', {}, String(d.people.length))));
      if (d && d.fetch && d.fetch.error) pills.push(el('span', {class: 'jt-pill', title: d.fetch.error}, 'offline'));
      parts.push(el('div', {class: 'jt-branch', 'data-ask': asks ? '1' : '0', 'data-work': work ? '1' : '0'}, el('div', {class: 'jt-wire'}), ...pills));
      parts.push(el('span', {class: 'jt-grow'}));
      parts.push(this._ib(SVG.invite, 'Invite someone', e => this._inviteMenu(e.currentTarget)));
    } else {
      parts.push(el('div', {class: 'jt-card', style: {cursor: 'default', width: 'auto', flex: '0 1 270px'}},
        el('span', {class: 'jt-cardg'}, glyph('idle')),
        el('div', {style: {minWidth: 0}}, el('div', {class: 'jt-cardl1'}, el('span', {}, 'Joint projects')),
          el('div', {class: 'jt-cardl2'}, S.mode === 'new' ? 'Start one' : S.mode === 'join' ? 'Join one' : S.projects ? S.projects.length + (S.projects.length === 1 ? ' project' : ' projects') : ''))));
      parts.push(el('span', {class: 'jt-grow'}));
    }
    parts.push(this._ib(SVG.list, 'All joint projects', () => this._chooser()), this._ib(SVG.plus, 'Start a joint project', () => this._show('new')));
    const bar = S.head.querySelector('.docked');
    S.head.replaceChildren(...parts);
    if (bar) S.head.append(bar);
    if (WB.cell && WB.cell.dock && !bar) WB.cell.dock(S.head);
  },

  _ib(html, title, fn) { return WB.el('button', {class: 'jt-ib', type: 'button', title, 'aria-label': title, html, onclick: fn}); },

  async _chooser() {
    const S = this._s;
    this._show('choose');
    await this._projects();
    if (!S.dead && S.mode === 'choose') { this._paintHead(); this._drawChoose(); }
  },

  /* ---- the chooser, as the agent's list of chats ---- */
  _drawChoose() {
    const S = this._s, el = WB.el, list = S.projects || [];
    const now = Date.now() / 1000;
    const rows = list.map(p => el('button', {class: 'jt-row', type: 'button', 'data-name': p.name, onclick: () => this._open(p.name)},
      el('span', {class: 'g'}, glyph(p.ask ? 'awaiting' : 'idle')),
      el('span', {class: 'n'}, p.name),
      el('span', {class: 'a'}, p.last ? ago(p.last.t, now) : 'new'),
      el('span', {class: 'l'}, p.error ? p.error : p.last ? (p.last.side === 'me' ? 'you' : p.last.who || '') + ': ' + (p.last.line || '') : (p.people || []).length > 1 ? 'nobody has posted yet' : 'nobody invited yet, nothing posted'),
      p.unread || p.ask ? el('span', {class: 'u', 'data-ask': p.ask ? '1' : '0'}, p.ask ? p.ask + (p.ask === 1 ? ' question' : ' questions') : p.unread + ' new') : el('span')));
    S.feed.replaceChildren(el('div', {class: 'jt-center'},
      ...(rows.length ? rows : [el('div', {class: 'jt-hint'}, 'No joint projects yet.')]),
      el('button', {class: 'jt-act', type: 'button', onclick: () => this._show('new')}, el('span', {html: SVG.plus}), 'Start a joint project'),
      el('button', {class: 'jt-act', type: 'button', onclick: () => this._show('join')}, el('span', {html: SVG.join}), 'Join one you were invited to')));
    S.scroll.scrollTop = 0;
  },

  /* ---- start / join ---- */
  _drawForm(mode) {
    const S = this._s, el = WB.el, F = S.form, info = S.info || {};
    const name = el('input', {type: 'text', id: 'jt-name', 'aria-label': 'Project name', placeholder: 'emissions-forecast', autocomplete: 'off', spellcheck: 'false', maxlength: 40, value: F.name || ''});
    const who = el('input', {type: 'text', id: 'jt-invite', 'aria-label': 'GitHub user to invite', placeholder: 'their GitHub user name (optional)', autocomplete: 'off', spellcheck: 'false', value: F.invite || ''});
    const comp = el('input', {type: 'text', id: 'jt-comp', 'aria-label': 'Competition', placeholder: 'which competition', autocomplete: 'off', value: F.competition || ''});
    const repo = el('input', {type: 'text', id: 'jt-repo', 'aria-label': 'Repo to join', placeholder: 'owner/repo', autocomplete: 'off', spellcheck: 'false', value: F.repo || ''});
    const go = el('button', {class: 'jt-go', type: 'button', id: 'jt-go'});
    const note = el('div', {class: 'jt-cap'});
    const err = el('div', {class: 'jt-err'});
    const okName = () => /^[a-z0-9][a-z0-9-]{2,39}$/.test(name.value.trim().toLowerCase());
    const okRepo = () => /^[A-Za-z0-9][A-Za-z0-9-]{0,38}\/[A-Za-z0-9._-]{1,100}$/.test(repo.value.trim());
    const sync = () => {
      F.name = name.value; F.invite = who.value; F.competition = comp.value; F.repo = repo.value;
      if (mode === 'new') {
        const users = who.value.split(/[\s,]+/).filter(Boolean);
        go.textContent = users.length ? 'Create the private repo and invite ' + (users.length === 1 ? '@' + users[0].replace(/^@/, '') : users.length + ' people') : 'Create the private repo';
        go.disabled = !okName() || (F.kind === 'competition' && !comp.value.trim());
        note.textContent = info.can_local ? 'A test copy: this makes a local repo, no GitHub repo and no invite.' : 'Makes a private GitHub repo under your account. The invite goes out when you click this, and only then.';
      } else { go.textContent = 'Join'; go.disabled = !okRepo(); note.textContent = info.can_local ? 'A test copy: this joins a repo on this disk. Try maya-gh/lag-features; GitHub is never asked.' : 'You accepted their GitHub invite first; this clones it here.'; }
    };
    [name, who, comp, repo].forEach(i => i.addEventListener('input', sync));
    const seg = el('div', {class: 'jt-seg', role: 'group', 'aria-label': 'Kind'}, ...(info.kinds || ['general', 'competition', 'hackathon']).map(k =>
      el('button', {type: 'button', 'aria-pressed': String(F.kind === k), onclick: () => { F.kind = k; sync(); this._drawForm(mode); }}, k[0].toUpperCase() + k.slice(1))));
    go.onclick = async () => {
      go.disabled = true; err.textContent = '';
      const r = mode === 'new'
        ? await jpost('/api/joint/new', {name: name.value.trim().toLowerCase(), invite: who.value, kind: F.kind, competition: comp.value, pane: await this._myPane(), project: WB.project})
        : await jpost('/api/joint/join', {repo: repo.value.trim(), pane: await this._myPane()});
      if (S.dead) return;
      if (r && r.error) { err.textContent = r.error; sync(); return; }
      S.form = {kind: 'general'};
      await this._projects();
      if (S.dead) return;
      const nm = r.name || (S.projects.find(p => p.repo === repo.value.trim()) || S.projects[S.projects.length - 1] || {}).name;
      if (r && r.said && r.said.length) WB.toast(r.said[r.said.length - 1].slice(0, 160));
      if (nm) this._open(nm); else this._chooser();
    };
    S.feed.replaceChildren(el('div', {class: 'jt-center'}, el('div', {class: 'jt-form'},
      el('h3', {}, mode === 'new' ? 'Start a joint project' : 'Join a joint project'),
      ...(mode === 'new' ? [
        el('label', {}, 'Name', name),
        el('label', {}, 'Invite someone', who),
        seg,
        ...(F.kind === 'competition' ? [el('div', {class: 'jt-warn'}, el('b', {}, 'Competition. '), (info.warning || '').replace(/^WARNING \(competition\):\s*/, '')), el('label', {}, 'Which competition', comp)] : []),
      ] : [el('label', {}, 'Repo', repo)]),
      el('div', {class: 'jt-btns'}, go, el('button', {class: 'jt-ghost', type: 'button', onclick: () => this._chooser()}, 'Cancel')),
      note, err)));
    sync();
    setTimeout(() => { const f = mode === 'new' ? name : repo; if (!S.dead && f.isConnected) f.focus(); }, 30);
  },

  /* the agent pane this one wakes by default: the chat he works in most (the newest top-level, not a worker) */
  async _myPane() {
    try {
      const r = await WB.get('/api/agent/live');
      const rows = (r.agents || []).filter(a => !a.parent && !a.ghost);
      rows.sort((a, b) => (b.running ? 1 : 0) - (a.running ? 1 : 0) || (b.created || 0) - (a.created || 0));
      return rows.length ? rows[0].key : '';
    } catch (_) { return ''; }
  },

  /* ---- the conversation ---- */
  _who(it) {
    const el = WB.el, me = it.side === 'me', ts = Number.isFinite(it.t) ? it.t : 0;
    const odd = it.tamper && it.side === 'them';
    const nm = odd ? (String(it.id || '').startsWith('gone-') ? 'tool' : 'not you') : it.by === 'person' ? (me ? 'you' : it.who || '') : it.agent || 'agent';
    const role = odd ? '' : it.by === 'person' ? '' : me ? 'your agent' : (it.who || '') + "'s agent";
    return el('div', {class: 'jt-who'}, el('span', {html: SVG[it.by === 'person' ? 'person' : 'agent']}), el('b', {}, nm), it.sent ? el('i', {class: 'jt-dev', 'data-who': it.sent.c, title: 'sent from ' + (it.sent.dev || '')}, it.sent.dev || '') : null, role ? el('i', {}, role) : null, el('time', {title: new Date(ts * 1000).toLocaleString('en-GB'), datetime: new Date(ts * 1000).toISOString()}, clock(ts)));
  },

  _text(s, cls) {
    s = String(s ?? '');
    const el = WB.el, long = s.length > FOLD_CHARS || s.split('\n').length > FOLD_LINES;
    const t = el('div', {class: 'jt-txt' + (cls ? ' ' + cls : '') + (long ? ' clamp' : '')}, s);
    if (!long) return t;
    const b = el('button', {class: 'jt-sh', type: 'button', onclick: () => { const on = t.classList.toggle('clamp'); b.textContent = on ? 'Show more' : 'Show less'; }}, 'Show more');
    return el('div', {}, t, b);
  },

  _kv(pairs) {
    return pairs && pairs.length ? WB.el('div', {class: 'jt-kv'}, ...pairs.map(([k, v]) => WB.el('span', {title: k + '=' + v}, WB.el('i', {}, k + '='), v))) : null;
  },

  _body(it, d, byId) {
    const el = WB.el, S = this._s, now = Date.now() / 1000;
    const flag = it.tamper ? el('div', {class: 'jt-flag', title: 'The tool compared this with what this clone wrote. It is shown as text; nothing here acts on it.'}, it.tamper) : it.flag ? el('div', {class: 'jt-flag', title: 'The tool noticed wording that reads like an instruction. It is shown as text; nothing here acts on it.'}, 'reads like an instruction: ' + it.flag.join(', ')) : null;
    if (it.k === 'note') {
      return el('div', {}, it.title ? el('div', {class: 'jt-t'}, it.title) : null, it.body ? this._text(it.body) : null,
        it.tags && it.tags.length ? el('div', {class: 'jt-tags'}, ...it.tags.map(t => el('span', {}, '#' + t))) : null, flag);
    }
    if (it.k === 'claim') {
      const st = it.state, g = {live: 'working', stale: 'stalled', done: 'ended', failed: 'dead', abandoned: 'stopped'}[st] || 'idle';
      const left = st === 'live' ? Math.max(0, (Number(it.ttl_h) || 0) - (now - (Number(it.t) || 0)) / 3600) : 0;
      const word = {live: 'running, holds ' + (left < 1 ? Math.round(left * 60) + ' min' : Math.round(left) + ' h'), stale: 'lapsed, free to take', done: 'done', failed: 'failed', abandoned: 'abandoned'}[st] || st || '';
      return el('div', {class: 'jt-claim', 'data-st': st}, glyph(g), el('div', {class: 'jt-ct'},
        el('div', {}, el('span', {class: 'jt-t'}, it.title || 'claimed work'), ' ', el('span', {class: 'jt-sub'}, 'claimed · ' + word)),
        this._kv(it.setup), it.body ? this._text(it.body) : null, flag));
    }
    if (it.k === 'result') {
      const g = {done: 'ended', failed: 'dead', abandoned: 'stopped'}[it.status] || 'ended';
      const claim = it.claim && byId.get(it.claim);
      return el('div', {class: 'jt-card2', 'data-st': it.status},
        el('div', {class: 'jt-res'},
          el('div', {}, el('div', {class: 'jt-kh'}, glyph(g), el('b', {}, 'Result'), it.status ? '· ' + it.status : ''), it.title ? el('div', {class: 'jt-t'}, it.title) : null, it.summary ? this._text(it.summary) : null),
          it.score ? el('div', {class: 'jt-score', title: 'score'}, el('b', {}, it.score), el('span', {}, 'score')) : null),
        it.body ? this._text(it.body) : null, this._kv(it.data),
        el('div', {class: 'jt-foot'}, claim ? el('span', {}, it.took != null ? 'took ' + span(it.took) : 'claimed earlier') : el('span', {}, 'no claim behind it')), flag);
    }
    if (it.k === 'ask') {
      const open = it.open, forme = open && it.for_me, answers = (it.answers || []).map(id => byId.get(id)).filter(Boolean);
      const foot = el('div', {class: 'jt-foot'});
      if (open) {
        foot.append(el('span', {class: 'jt-wait'}, 'waiting for an answer · ' + ago(it.t)));
        if (it.side === 'them') foot.append(el('button', {type: 'button', 'data-answer': it.id, onclick: () => this._answerTo(it)}, 'Answer'));
      } else foot.append(el('span', {class: 'ok'}, '✓ answered'));
      return el('div', {class: 'jt-card2', 'data-open': open ? '1' : '0', 'data-forme': forme ? '1' : '0', 'data-ask': it.id},
        el('div', {class: 'jt-kh'}, glyph(open ? 'awaiting' : 'ended'), el('b', {}, 'Question'), el('span', {class: 'jt-to'}, it.to && it.to.length ? 'to ' + it.to.join(', ') : 'to anyone')),
        this._text(it.body), flag,
        ...answers.map(a => el('div', {class: 'jt-ans', 'data-side': a.side, 'data-by': a.by, 'data-c': cc(a)}, this._who(a), this._text(a.body),
          el('button', {class: 'jt-see', type: 'button', onclick: () => this._goTo(a.id)}, 'see in the thread'))), foot);
    }
    /* an answer: in the question's card, matched to it, and here too, in full, where it landed, so the thread reads top to bottom ("I like that questions are matched
       with answers but I also want to read their full answers in a feed"); the pointer is the link back to the question */
    const q = byId.get(it.ask);
    return el('div', {}, el('div', {class: 'jt-ptr', 'data-ans': it.id}, 'answers', q ? el('q', {}, '“' + String(q.body || '').replace(/\s+/g, ' ').slice(0, 70) + '”') : el('q', {}, 'a question that is not here'),
      q ? el('button', {type: 'button', onclick: () => this._goTo(q.id)}, 'see question') : null), it.body ? this._text(it.body) : null, flag);
  },

  _draw(fresh, first) {
    const S = this._s, el = WB.el, d = S.data;
    if (!d || S.mode !== 'chat') return;
    // while he reads higher up, the post he is on stays where it is on screen (the old distance-from-the-bottom slid the page under him as each new post came in)
    const sr = S.scroll.getBoundingClientRect().top, anchor = [...S.feed.querySelectorAll('[data-id]')].find(e => e.getBoundingClientRect().bottom > sr + 1);
    const anchorId = anchor && anchor.dataset.id, anchorAt = anchor ? anchor.getBoundingClientRect().top - sr : 0, keepTop = S.scroll.scrollTop;
    const items = d.items, byId = new Map(items.map(i => [i.id, i]));
    const out = [];
    if (d.earlier) out.push(el('button', {class: 'jt-more', type: 'button', onclick: () => { S.all = true; S.stick = false; this._load(false, true); }}, d.earlier + ' earlier posts'));
    if (!items.length && !S.pending.length) out.push(el('div', {class: 'jt-hint'}, 'Nothing here yet. Say hello: the people you invited see it, and so do their agents.'));
    let prev = null;
    for (const it of items) {
      if (!prev || dayKey(prev.t) !== dayKey(it.t)) out.push(el('div', {class: 'jt-day'}, dayLabel(it.t)));
      if (S.divider && it.id === S.divider) out.push(el('div', {class: 'jt-new', id: 'jt-new'}, 'New'));
      const same = prev && prev.who === it.who && prev.by === it.by && prev.agent === it.agent && it.t - prev.t < 600 && dayKey(prev.t) === dayKey(it.t) && !['result', 'ask'].includes(prev.k) && !['result', 'ask'].includes(it.k);
      const node = el('div', {class: 'jt-it' + (same ? '' : ' first') + (fresh.has(it.id) ? ' fresh' : ''), 'data-id': it.id, 'data-k': it.k, 'data-side': it.side, 'data-by': it.by, 'data-c': cc(it)},
        ...(same || it.k === 'answer' ? [] : [this._who(it)]), this._body(it, d, byId));
      if (it.k === 'answer') { node.classList.remove('first'); node.prepend(this._who(it)); }
      out.push(node);
      prev = it;
    }
    for (const p of S.pending) out.push(this._pendingNode(p));
    S.feed.replaceChildren(...out);
    S.ids = new Set(items.map(i => i.id));
    if (first) {
      this._toBottom(true);               // it opens at the newest post, as a chat app does ("why do I have to nonstop scroll up"); the New divider stays in the feed
    } else if (S.stick) this._toBottom();
    else {
      const back = anchorId && S.feed.querySelector('[data-id="' + CSS_escape(anchorId) + '"]');
      S.scroll.scrollTop = back ? keepTop + (back.getBoundingClientRect().top - S.scroll.getBoundingClientRect().top - anchorAt) : keepTop;
      const n = fresh.size; S.away += n;
      if (n) { S.jump.textContent = '↓ ' + S.away + (S.away === 1 ? ' new message' : ' new messages'); S.jump.hidden = false; }
    }
  },

  _pendingNode(p) {
    const el = WB.el;
    const n = el('div', {class: 'jt-it first' + (p.err ? '' : ' jt-mine-send'), 'data-side': 'me', 'data-by': 'person', 'data-c': '0', 'data-pending': '1'},
      el('div', {class: 'jt-who'}, el('span', {html: SVG.person}), el('b', {}, 'you'), el('i', {}, p.err ? 'not sent' : 'sending…')), this._text(p.text));
    if (p.err) n.append(el('div', {class: 'jt-err'}, p.err, el('button', {type: 'button', onclick: () => { const now = this._s.ta.value; this._s.pending = this._s.pending.filter(x => x !== p); this._s.ta.value = now.trim() && now.trim() !== p.text ? p.text + '\n\n' + now : p.text; this._s.kind = p.kind; this._s.reply = p.ask && this._s.data ? this._s.data.items.find(i => i.id === p.ask) : null; this._draw(new Set()); this._paintComposer(); this._s.ta.focus(); }}, 'Edit and retry')));
    return n;
  },

  _goTo(id) {
    const n = this._s.feed.querySelector('[data-ask="' + CSS_escape(id) + '"]') || this._s.feed.querySelector('[data-id="' + CSS_escape(id) + '"]');
    if (n) { this._s.stick = false; n.scrollIntoView({block: 'center', behavior: matchMedia('(prefers-reduced-motion:reduce)').matches ? 'auto' : 'smooth'}); }
  },

  /* ---- reading marks ---- */
  _scrolled() {
    const S = this._s, near = S.scroll.scrollHeight - S.scroll.scrollTop - S.scroll.clientHeight < 70;
    S.stick = near;
    if (near) { S.away = 0; S.jump.hidden = true; this._maybeSeen(); }
  },

  _toBottom(force) {
    const S = this._s;
    if (force) { S.stick = true; S.away = 0; S.jump.hidden = true; }
    S.scroll.scrollTop = S.scroll.scrollHeight;
    if (force) this._maybeSeen();
  },

  /* read = the pane is showing, the window has focus, and the newest post is on screen */
  _maybeSeen() {
    const S = this._s;
    if (!S || S.dead || S.mode !== 'chat' || !S.data || !S.data.unread || document.hidden || !S.root.getClientRects().length) return;
    const near = S.scroll.scrollHeight - S.scroll.scrollTop - S.scroll.clientHeight < 90;
    if (!near) return;
    clearTimeout(S.seenT);
    S.seenT = setTimeout(async () => {
      if (S.dead || document.hidden) return;
      const name = S.name, data = S.data;   // he may switch project while /seen is out: mark the one that was seen
      const r = await jpost('/api/joint/seen', {name});
      if (r && r.ok) { if (data) data.unread = 0; if (window.WBjoint) WBjoint.read(name); }
    }, 900);
  },

  /* ---- the composer: what he types goes to the repo as him ---- */
  _paintComposer() {
    const S = this._s, chat = S.mode === 'chat' && S.data;
    S.dock.hidden = !chat; S.scrim.hidden = !chat;
    if (!chat) return;
    const d = S.data, others = d.people.filter(p => p.side === 'them');
    const answering = S.reply;
    if (answering) { S.kind = 'answer'; S.to = ''; }
    else if (S.kind === 'answer') S.kind = 'note';
    S.kindChip.textContent = S.kind === 'answer' ? 'Answering' : S.kind === 'ask' ? 'Ask' + (S.to ? ' ' + S.to : '') : 'Say';
    S.kindChip.dataset.ask = S.kind === 'ask' ? '1' : '0';
    S.kindChip.title = S.kind === 'ask' ? 'A question: it waits for an answer. Click to change.' : S.kind === 'answer' ? '' : 'Say something, or click to ask a question';
    S.kindChip.hidden = S.kind === 'answer';
    S.quote.hidden = !answering;
    S.quote.replaceChildren();
    if (answering) S.quote.append(WB.el('span', {}, 'Answering ' + (answering.by === 'person' ? answering.who : answering.agent || answering.who)), WB.el('q', {}, '“' + String(answering.body || '').replace(/\s+/g, ' ').slice(0, 90) + '”'),
      WB.el('button', {type: 'button', 'aria-label': 'Cancel the answer', onclick: () => { S.reply = null; this._paintComposer(); }}, '×'));
    S.ta.placeholder = S.kind === 'ask' ? 'Ask a question…' : answering ? 'Your answer…' : others.length ? 'Write to the conversation, ' + others.map(p => p.who).join(', ') + ' and your agents…' : 'Write to the conversation…';
    const pane = d.pane;
    S.agentChip.dataset.on = S.wake && pane ? '1' : '0';
    S.agentChip.replaceChildren(WB.el('span', {class: 'dot'}), pane ? (S.wake ? 'Your agent hears' : 'Agent muted') : 'Pick your agent');
    S.agentChip.title = pane ? 'Your agent is woken with what you type here, so it can answer in this conversation. Click to change.' : 'No agent of yours is linked to this project yet';
    S.as.textContent = 'as ' + (d.me || 'you');
    S.as.title = 'Posts as you, the person: not as one of your agents';
    this._grow();
  },

  _cycleKind() {
    const S = this._s;
    if (!S.data) return;
    if (S.kind === 'note') { S.kind = 'ask'; S.to = ''; }
    else if (S.kind === 'ask') {
      const names = S.data.people.filter(p => p.side === 'them').map(p => p.who);
      const i = names.indexOf(S.to);
      if (!S.to && names.length) S.to = names[0]; else if (i >= 0 && i < names.length - 1) S.to = names[i + 1]; else { S.kind = 'note'; S.to = ''; }
    }
    this._paintComposer(); S.ta.focus();
  },

  _answerTo(q) { const S = this._s; S.reply = q; this._paintComposer(); S.ta.focus(); },

  _grow() { const t = this._s.ta; t.style.height = 'auto'; t.style.height = Math.min(200, t.scrollHeight) + 'px'; },

  _key(e) {
    const S = this._s;
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); this._send(); }
    else if (e.key === 'Escape' && S.reply) { S.reply = null; this._paintComposer(); }
  },

  async _send() {
    const S = this._s, text = S.ta.value.trim();
    if (!text || !S.data || S.sending) return;
    const p = {text, kind: S.kind, ask: S.reply ? S.reply.id : '', at: Date.now() / 1000};
    S.pending.push(p); S.sending = true; S.ta.value = ''; this._grow();
    S.reply = null; const kind = S.kind === 'answer' ? 'answer' : S.kind, to = S.to;
    S.kind = 'note'; S.to = '';
    this._draw(new Set()); this._toBottom(true); this._paintComposer();
    let r;
    try { r = await jpost('/api/joint/say', {name: S.name, kind, text, ask: p.ask, to, wake: S.wake}); } catch (e) { r = {error: 'the server did not answer'}; }
    S.sending = false;
    if (S.dead) return;
    if (r && r.error) { p.err = r.error; this._draw(new Set()); return; }
    await this._load(false);
    if (S.pending.includes(p)) { S.pending = S.pending.filter(x => x !== p); this._draw(new Set()); }
  },

  /* ---- small menus ---- */
  _place(anchor) {
    const S = this._s, a = anchor.getBoundingClientRect(), b = S.pop.parentNode.getBoundingClientRect();
    S.pop.hidden = false;
    S.pop.style.left = Math.max(4, Math.min(a.left - b.left, b.width - S.pop.offsetWidth - 4)) + 'px';
    const below = a.top - b.top < b.height / 2;
    S.pop.style.top = below ? (a.bottom - b.top + 6) + 'px' : 'auto';
    S.pop.style.bottom = below ? 'auto' : (b.bottom - a.top + 6) + 'px';
  },

  async _agentMenu(anchor) {
    const S = this._s, el = WB.el;
    if (!S.pop.hidden && S.pop.dataset.m === 'agent') { S.pop.hidden = true; return; }
    S.pop.dataset.m = 'agent';
    let rows = [];
    try { rows = ((await WB.get('/api/agent/live')).agents || []).filter(a => !a.parent && !a.ghost); } catch (_) {}
    if (S.dead || !S.data) return;
    const cur = S.data.pane;
    S.pop.replaceChildren(
      el('div', {class: 'jt-cap'}, 'Your agent is woken with what you type here, so it can answer in the conversation.'),
      ...rows.map(a => el('button', {class: 'jt-opt', type: 'button', 'aria-current': String(a.key === cur), onclick: async () => {
        S.pop.hidden = true; await jpost('/api/joint/link', {name: S.name, pane: a.key, project: WB.project}); if (S.dead) return; S.wake = true; ls.set('wb.joint.wake', '1'); this._load(true);
      }}, a.title || a.name || a.key, a.running ? el('small', {}, 'working') : null)),
      ...(cur ? [el('button', {class: 'jt-opt', type: 'button', onclick: () => { S.wake = !S.wake; ls.set('wb.joint.wake', S.wake ? '1' : '0'); S.pop.hidden = true; this._paintComposer(); }}, S.wake ? 'Do not wake it for now' : 'Wake it again')] : []),
      ...(rows.length ? [] : [el('div', {class: 'jt-cap'}, 'No agent chat is open.')]));
    this._place(anchor);
  },

  _inviteMenu(anchor) {
    const S = this._s, el = WB.el;
    if (!S.name) return;
    if (!S.pop.hidden && S.pop.dataset.m === 'invite') { S.pop.hidden = true; return; }
    S.pop.dataset.m = 'invite';
    const input = el('input', {type: 'text', id: 'jt-invite2', 'aria-label': 'GitHub user to invite', placeholder: 'their GitHub user name', autocomplete: 'off', spellcheck: 'false',
      style: {background: 'var(--bg)', color: 'var(--ink)', border: '1px solid var(--line)', borderRadius: '6px', padding: '6px 9px', font: '13px var(--ui)'}});
    const msg = el('div', {class: 'jt-cap'});
    const go = el('button', {class: 'jt-go', type: 'button', disabled: true}, 'Send the GitHub invite');
    input.oninput = () => { go.disabled = !/^@?[A-Za-z0-9][A-Za-z0-9-]{0,38}$/.test(input.value.trim()); };
    go.onclick = async () => {
      go.disabled = true; msg.textContent = '';
      const r = await jpost('/api/joint/invite', {name: S.name, user: input.value.trim()});
      if (S.dead) return;
      msg.textContent = r && r.error ? r.error : ((r && r.said) || []).join(' ').slice(0, 220);
      if (r && r.error) input.oninput(); else input.value = '';   // refused: Send again works without editing
    };
    S.pop.replaceChildren(el('b', {style: {fontSize: '13px'}}, 'Invite someone to ' + S.name),
      ...(S.data && S.data.kind === 'competition' ? [el('div', {class: 'jt-warn'}, el('b', {}, 'Competition. '), (S.data.warning || '').replace(/^WARNING \(competition\):\s*/, ''))] : []),
      input, go, msg, el('div', {class: 'jt-cap'}, 'GitHub emails them. The invite goes when you click, not before.'));
    this._place(anchor);
    setTimeout(() => { if (!S.dead && input.isConnected) input.focus(); }, 30);
  },
});

const el0 = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const CSS_escape = s => (window.CSS && CSS.escape ? CSS.escape(s) : String(s).replace(/"/g, '\\"'));
})();
