/* Agent pane — a real Claude Code session in this project, in the browser.
 *
 * The server keeps ONE long-lived `claude` process per session and speaks
 * stream-json both ways, so this is not a chat log: it is the terminal client's
 * job done in HTML. Model, effort and permission mode are switchers; a gated
 * tool becomes an approve / deny / always card; a subagent's work nests under
 * the Task call that spawned it; interrupt stops a turn without killing the
 * conversation.
 *
 * SHAPE. Modelled on the Claude Code VS Code extension, because that is what
 * the user asked for and it is the right answer for a 330px split cell: one
 * header line, a flat scan-list of thin rows, one composer box. Everything that
 * is configuration rather than conversation lives behind the ⋯ menu. The rules
 * that keep it quiet:
 *
 *   · status is a 5px DOT, never a coloured chip — the eye runs down the tool
 *     names, and colour only marks what went wrong;
 *   · rows have no card, no border and no fill. Indentation is the structure;
 *   · nothing occupies fixed vertical space that isn't the conversation. Usage
 *     is two numbers on the composer's toolbar, with the breakdown on hover;
 *   · the permission mode lives on a pill by the composer, and that pill is
 *     the standing warning when permissions are bypassed.
 *
 * Two rules this file keeps:
 *  · colours are `var(--token)` strings inside inline styles, never WB.css()
 *    snapshots, so a theme flip repaints without a remount;
 *  · every POST carries the session token from /api/agent/state. The server
 *    binds localhost with no auth, and with permissions bypassed a cross-origin
 *    POST would be code execution — see the note at the top of panes/agent.py.
 */

// Served as one source by pane_bundle.py; every object is created per cell.
// @include agent/lifecycle.js
// @include agent/composer.js
// @include agent/menus.js
// @include agent/transport.js
// @include agent/sessions.js
// @include agent/picker.js
// @include agent/status.js
// @include agent/transcript.js
// @include agent/tools.js
// @include agent/streaming.js
// @include agent/replyline.js
// @include agent/missed.js

WB.registerPane('agent', {
  ...agentLifecycle,
  ...agentComposer,
  ...agentMenus,
  ...agentTransport,
  ...agentSessions,
  ...agentPicker,
  ...agentStatus,
  ...agentTranscript,
  ...agentTools,
  ...agentStreaming,
  ...agentReplyLine,
  ...agentMissed,
});
