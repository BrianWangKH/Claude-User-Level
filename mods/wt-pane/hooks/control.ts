// Reads wt_controls.py's output and decides what the pane's buttons do: the rows come from the driver (the decisions are
// wt_controls.py's, module doc); this file only parses them and keeps the pressed buttons' state. No drawing here.
import type {
  Action, Armed, Control, FlowMode, LimitSource, Notice, Notices, Pending, PlannedRow, QueueLimits, QueueRow,
} from '../types'

// The output version this pane reads; wt_controls.py raises it when a field is removed or renamed.
export const SCHEMA = 1
export const TOPIC = /^[a-z0-9][a-z0-9-]{0,63}$/

// LangGraph uses the run ID as its thread ID. The same topic can start a new thread.
export function runningGraphs(controls: Control[]) {
  return controls.filter((item): item is Control & { driver: NonNullable<Control['driver']> } => {
    const run = item.driver
    return run?.running === true && run.state === 'running' && run.topic === item.topic
      && typeof run.thread === 'string' && run.thread.trim().length > 0
  })
}

export type Controls = {
  controls: Control[]
  error?: string
  queue?: QueueRow[] // wt_queue.py status: the queue in order
  planned?: PlannedRow[] // planned topics nobody queued yet
  queueLimits?: QueueLimits
  flowMode?: FlowMode // the main checkout's flow mode; undefined until wt_controls.py answered
  flowModeError?: string // wt_controls.py couldn't read the flow mode
  localBlocker?: string // why the flow mode can't switch now (wt_controls.py --local)
}

const ACTIONS = new Set<string>(['launch', 'resume', 'stop'])

// The button's words. The prompt it sends is always `wt <action> <topic>`, except the merge (`wt merge`) and the
// promote (`wt queue first`), which the row's own key says.
const LABELS: Record<string, string> = {
  launch: 'launch',
  stop: 'stop',
  resume: 'run again',
  merge: 'approve merge',
  promote: 'move to front',
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

// One row, kept when it names its topic; the fields it doesn't have stay absent (the pane shows nothing for them).
function rowOf(value: unknown): Control | undefined {
  if (!isObject(value) || typeof value.topic !== 'string') return undefined
  const action = typeof value.action === 'string' && ACTIONS.has(value.action) ? (value.action as Action) : undefined
  return { ...(value as unknown as Control), held: value.held === true, action }
}

const QUEUE_STATES = new Set<string>(['waiting', 'started', 'merged'])
const LIMIT_SOURCES = new Set<string>(['home', 'local', 'home (local invalid)'])

function queueRowOf(value: unknown): QueueRow | undefined {
  if (!isObject(value) || typeof value.topic !== 'string' || !TOPIC.test(value.topic)) return undefined
  return {
    topic: value.topic,
    state: typeof value.state === 'string' && QUEUE_STATES.has(value.state) ? (value.state as QueueRow['state']) : undefined,
    why: typeof value.why === 'string' ? value.why : undefined,
    run: typeof value.run === 'number' ? value.run : undefined,
    error: typeof value.error === 'string' ? value.error : undefined,
  }
}

function plannedRowOf(value: unknown): PlannedRow | undefined {
  if (!isObject(value) || typeof value.topic !== 'string' || !TOPIC.test(value.topic)) return undefined
  const after = Array.isArray(value.after) ? value.after.filter((t): t is string => typeof t === 'string' && TOPIC.test(t)) : undefined
  return {
    topic: value.topic,
    order: typeof value.order === 'number' ? value.order : undefined,
    after,
    estUsd: typeof value.est_usd === 'number' ? value.est_usd : undefined,
    error: typeof value.error === 'string' ? value.error : undefined,
  }
}

// wt_controls.py "queue_limits" (wt_queue.limits); undefined when absent or not an object.
function queueLimitsOf(value: unknown): QueueLimits | undefined {
  if (!isObject(value)) return undefined
  const given = isObject(value.source) ? value.source : {}
  const sourceOf = (limit: string): LimitSource | undefined =>
    typeof given[limit] === 'string' && LIMIT_SOURCES.has(given[limit] as string) ? (given[limit] as LimitSource) : undefined
  return {
    workers: typeof value.workers === 'number' ? value.workers : undefined,
    usd: typeof value.usd === 'number' ? value.usd : undefined,
    source: { workers: sourceOf('workers'), usd: sourceOf('usd') },
  }
}

// wt_controls.py's output: {"schema", "controls", "queue", "planned", "queue_limits", "flow_mode"} (module doc). Another
// schema or unreadable output is the error the pane shows instead of rows.
export function parseControls(stdout: string): Controls {
  let document: unknown
  try {
    document = JSON.parse(stdout)
  } catch {
    return { controls: [], error: 'wt_controls.py printed no JSON' }
  }
  if (!isObject(document) || document.schema !== SCHEMA) {
    const found = isObject(document) ? String(document.schema) : 'no object'
    return { controls: [], error: `wt_controls.py printed schema ${found}; the pane reads schema ${SCHEMA}` }
  }
  const rows = Array.isArray(document.controls) ? document.controls.map(rowOf) : []
  const flowMode = document.flow_mode === 'local' || document.flow_mode === 'origin' ? document.flow_mode : undefined
  return {
    controls: rows.filter((row): row is Control => row !== undefined),
    queue: Array.isArray(document.queue) ? document.queue.map(queueRowOf).filter((r): r is QueueRow => r !== undefined) : [],
    planned: Array.isArray(document.planned) ? document.planned.map(plannedRowOf).filter((r): r is PlannedRow => r !== undefined) : [],
    queueLimits: queueLimitsOf(document.queue_limits),
    flowMode,
    flowModeError: typeof document.flow_mode_error === 'string' ? document.flow_mode_error : undefined,
    localBlocker: typeof document.local_blocker === 'string' ? document.local_blocker : undefined,
  }
}

// What a press is judged against: the row's state, so a pressed button frees itself when the row changes.
export function markOf(row: Control | undefined): string | undefined {
  if (!row) return undefined
  const driver = row.driver
  return [driver?.state, driver?.node, driver?.rounds, driver?.judge_calls, row.action, row.merge ? 'merge' : '', row.promote?.position]
    .map(part => String(part ?? ''))
    .join('|')
}

// What the person types to answer a wait: the environment tests have commands of their own, any other wait takes a decision.
export function answerCommandOf(row: Control): string {
  return row.driver?.environment?.commands.join(' or ') || `wt resume ${row.topic} <decision>`
}

// The button a row offers: the merge approval and the promote come before the run's own action; a row with a wait
// offers none (its question and the typed `wt resume` say what to do).
export function buttonOf(row: Control): { action: string; text: string; prompt: string } | undefined {
  if (row.merge) return { action: 'merge', text: LABELS.merge, prompt: `wt merge ${row.topic}` }
  if (row.action) return { action: row.action, text: LABELS[row.action] ?? row.action, prompt: `wt ${row.action} ${row.topic}` }
  return undefined
}

export function label(action: string, isArmed: boolean): string {
  const text = LABELS[action] ?? action
  return isArmed ? `confirm ${text}?` : text
}

// A press once arms the button; the second press within confirm_seconds sends it (the armed record's untilMs).
export function pressOf(armed: Armed, topic: string, action: string, nowMs: number): 'arm' | 'send' {
  return armed.topic === topic && armed.action === action && nowMs < armed.untilMs ? 'send' : 'arm'
}

// prompt.submit resolves `drop` when the prompt did not enter (a hook refused it, or the engine did): the button was
// refused then, and the drop text is the reason.
export function sentOutcome(drop: string | undefined): 'accepted' | 'refused' {
  return drop === undefined ? 'accepted' : 'refused'
}

// The pending presses still waiting: until their time limit, and while the topic's row still reads as it did at the press.
export function settle(pending: Pending[], markNow: (topic: string) => string | undefined, nowMs: number): Pending[] {
  return pending.filter(item => nowMs < item.untilMs && markNow(item.topic) === item.mark)
}

// The prompt the pane's `queue all` sends: every planned topic without an error, in the order wt_queue.py
// listed them; undefined when there is none.
export function queueAllText(planned: PlannedRow[]): string | undefined {
  const topics = planned.filter(row => !row.error).map(row => row.topic)
  return topics.length > 0 ? `wt queue ${topics.join(' ')}` : undefined
}

// The line under the queue: each effective limit and where it comes from; undefined without limits.
export function queueLimitsText(limits: QueueLimits | undefined): string | undefined {
  if (!limits || (limits.workers === undefined && limits.usd === undefined)) return undefined
  const part = (text: string, source: LimitSource | undefined) => (source ? `${text} (${source})` : text)
  const parts = [
    ...(limits.workers !== undefined ? [part(`${limits.workers} worker(s)`, limits.source.workers)] : []),
    ...(limits.usd !== undefined ? [part(`$${limits.usd}`, limits.source.usd)] : []),
  ]
  return `limits: ${parts.join(' · ')}`
}

export type WtEvent = { t?: string; kind?: string; topic?: string; text?: string }

// wt_events.py ATTENTION (a test checks the two lists agree).
const ATTENTION = new Set(['queue-failed', 'setting-loosened', 'setting-invalid', 'cgroup-off'])

export function needsYou(event: WtEvent): boolean {
  return ATTENTION.has(event.kind ?? '')
}

export function toastOf(event: WtEvent): string {
  return `${needsYou(event) ? 'needs you · ' : ''}${event.topic ?? '?'} ${event.kind ?? ''}: ${event.text ?? ''}`
}

// The events appended after `seen` characters of the log's text; a shorter text (replaced) starts over.
// A last line without its newline waits for the next read.
export function newEvents(text: string, seen: number): { events: WtEvent[]; seen: number } {
  const from = text.length < seen ? 0 : seen
  const end = text.lastIndexOf('\n') + 1
  if (end <= from) return { events: [], seen: from }
  const events: WtEvent[] = []
  for (const line of text.slice(from, end).split('\n')) {
    if (!line.trim()) continue
    try {
      const value = JSON.parse(line)
      if (isObject(value)) events.push(value as WtEvent)
    } catch {
      // a broken line is skipped
    }
  }
  return { events, seen: end }
}

export type LocalCommand = 'on' | 'off' | 'show'

// `wt local`, `wt local on`, `wt local off`: the flow mode (local target merges vs origin PRs).
export function localCommand(text: string): LocalCommand | undefined {
  const match = /^\s*wt\s+local(?:\s+(on|off))?\s*$/.exec(text)
  if (!match) return undefined
  return (match[1] as LocalCommand | undefined) ?? 'show'
}

// Only the person switches the mode: their Enter at the terminal or through Remote Control, never a plugin, a peer
// session or a notification. The one check that stays in the mod: a hook's UserPromptSubmit input carries no origin.
export function isPersonal(origin: { kind: string } | undefined): boolean {
  return origin?.kind === 'composer' || origin?.kind === 'bridge'
}

export function noticeOf(event: WtEvent): Notice {
  return { t: event.t ?? '', kind: event.kind ?? '', topic: event.topic ?? '', text: event.text ?? '', needs: needsYou(event) }
}

// One line of the Notices list: time (HH:MM), a mark for the ones that need the person, the whole text.
export function noticeLine(notice: Notice): string {
  const time = /T(\d\d:\d\d)/.exec(notice.t)?.[1] ?? notice.t
  return `${time} ${notice.needs ? '! ' : ''}${notice.topic} ${notice.kind}: ${notice.text}`
}

// The list after new notices: newest first, at most max; unread counts what arrived since it was opened.
export function addNotices(notices: Notices, added: Notice[], max: number): Notices {
  if (added.length === 0) return notices
  return {
    items: [...[...added].reverse(), ...notices.items].slice(0, max),
    unread: notices.open ? 0 : notices.unread + added.length,
    open: notices.open,
  }
}

// How long a toast stays: its length at chars_per_second, within [min, max]; one that needs the person, max.
export function toastMs(text: string, needs: boolean, limits: { min: number; max: number; charsPerSecond: number }): number {
  const seconds = needs ? limits.max : Math.min(limits.max, Math.max(limits.min, text.length / limits.charsPerSecond))
  return seconds * 1000
}
