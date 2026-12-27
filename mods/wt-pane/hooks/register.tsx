// Typing `wt pane`, or pressing the `wt pane` button in the band above the prompt (shown by default, config band_toggle),
// toggles a pane that shows the topics' driver runs. Everything comes from wt_controls.py (the driver's status --json,
// decided there): the mod draws and submits the typed `wt ...` prompt the button means. The toggle drops the prompt
// before it enters the session, so opening, closing and every redraw cost no tokens. Polling runs only while the pane
// is open. A planning session also toasts each new event of .hook-only/events.jsonl (wt_events.py) and keeps the Notices.
//
// The pane: one tab per running graph (click it to show that topic); the selected topic's desk with the agent that works now,
// animated, and the flow-judge figure under it while a flow-judge call runs; the elapsed time of the run; and the buttons:
//   launch         a topic not started (its plan names a branch)        `wt launch <topic>`
//   stop           a running run                                        `wt stop <topic>`
//   run again      a stopped run (a script step stopped it)             `wt resume <topic>`
//   approve merge  a held merge the person approves                     `wt merge <topic>`
//   move to front  a run queued behind the merge queue's head           `wt queue first <topic>`
// Below: the flow mode switch (`wt local on|off`), the queue (`wt queue <topic>`, `wt queue drop <topic>`, `wt queue all`)
// and the Notices. A press arms the button; the second press within confirm_seconds sends it. A wait at a role step shows its
// question and the typed `wt resume <topic> <decision>`: the pane has no text input, so the answer button shows that
// command as a toast for the person to type (the limit).
import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Armed, Control, Notices, Pending, PlannedRow, QueueRow, View } from '../types'
import {
  addNotices, answerCommandOf, buttonOf, isPersonal, label, localCommand, markOf, newEvents, noticeLine, noticeOf, parseControls, pressOf, runningGraphs,
  queueAllText, queueLimitsText, needsYou, sentOutcome, settle, toastMs, toastOf, type Controls, type LocalCommand,
} from './control'
import { elapsed, JUDGE_ROLE, sceneOf, type Files, type Scene } from './model'
import { deskCentre, fits, office, slotFor, type Desk, type Seated, type Walker } from './office'
import { encode, hex } from './sprite'

const PANE = 'wt-pane'
const TOGGLE = /^\s*wt\s+pane\s*$/
const SPINNER = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
// loadConfig reads ../config.json on every load. Keep DEFAULTS in sync for when the file is unreadable.
type Config = {
  poll_seconds: number
  spinner_ms: number
  controls_seconds: number // how often the pane asks wt_controls.py again (the rows poll every poll_seconds)
  controls_timeout_seconds: number // one wt_controls.py call is killed past this
  confirm_seconds: number // a button submits only on a second press within this
  pending_minutes: number // a sent button stays busy at most this long when no change shows
  hold_seconds: number // a tool call's bubble shows its verb this long, then the idle verb
  idle_verb: string
  colors: Record<string, string>
  verbs: Record<string, string>
  band_toggle: boolean // the `wt pane` button in the band above the prompt, so the pane is one press away
  events_poll_seconds: number // how often a planning session reads .hook-only/events.jsonl for toasts, pane open or not
  notices_max: number // events kept in the Notices list
  toast_min_seconds: number
  toast_max_seconds: number
  toast_chars_per_second: number
}

// mirror:begin DEFAULTS ../config.json
const DEFAULTS: Config = {
  "poll_seconds": 2,
  "spinner_ms": 250,
  "controls_seconds": 5,
  "controls_timeout_seconds": 10,
  "confirm_seconds": 5,
  "pending_minutes": 15,
  "hold_seconds": 5,
  "idle_verb": "thinking",
  "colors": {
    "spec-planner": "#33cccc",
    "spec-reviewer": "#4a7dff",
    "qa": "#33cc66",
    "developer": "#ddbb22",
    "code-reviewer": "#bb55dd",
    "flow-judge": "#e0e0e0",
    "other": "#9aa0a6"
  },
  "verbs": {
    "Bash": "running",
    "Read": "reading",
    "Grep": "reading",
    "Glob": "reading",
    "Edit": "writing",
    "Write": "writing",
    "NotebookEdit": "writing",
    "Agent": "assigning",
    "Task": "assigning",
    "SendMessage": "assigning"
  },
  "band_toggle": true,
  "events_poll_seconds": 15,
  "notices_max": 30,
  "toast_min_seconds": 6,
  "toast_max_seconds": 20,
  "toast_chars_per_second": 20
}
// mirror:end DEFAULTS

// Change the tag when View's fields change: it declines what an earlier version stored.
const view = atom({ plugin: 'wt-pane', key: 'view' } as const, { controls: [], nowMs: 0, tick: 0 } as View, {
  shape: 'view-5',
})
// The thread whose desk the pane shows, '' for the first one.
const tab = atom({ plugin: 'wt-pane', key: 'tab' } as const, '', { shape: 'tab-3' })
const NONE: Armed = { topic: '', action: '', untilMs: 0 }
const armed = atom({ plugin: 'wt-pane', key: 'armed' } as const, NONE, { shape: 'armed-2' })
// Buttons sent and waiting for their outcome (control.settle).
const sent = atom({ plugin: 'wt-pane', key: 'pending' } as const, [] as Pending[], { shape: 'pending-2' })
const NO_NOTICES: Notices = { items: [], unread: 0, open: false }
const noticesAtom = atom({ plugin: 'wt-pane', key: 'notices' } as const, NO_NOTICES, { shape: 'notices-1' })

let timers: { cancel: () => void }[] = []
let config: Config = DEFAULTS
// Whether the last poll found a running run: the spinner redraws only then.
let anyRunning = false
// Bumped by every stop: a refresh still reading files when the pane stopped draws nothing.
let generation = 0

// The events watcher (toasts), independent of the pane: its timer and how much of the log it has read.
let eventsTimer: { cancel: () => void } | undefined
let eventsSeen = 0

// A toast that stays long enough to read (config toast_*).
function toast($: EngineInterface, text: string, needs = false): void {
  const timeoutMs = toastMs(text, needs, {
    min: config.toast_min_seconds,
    max: config.toast_max_seconds,
    charsPerSecond: config.toast_chars_per_second,
  })
  void Promise.resolve()
    .then(() => $.ui.toast(text, { timeoutMs }))
    .catch(() => undefined)
}

function stop() {
  generation += 1
  for (const timer of timers) timer.cancel()
  timers = []
}

// Most files are optional: ask first, so a missing path is an answer and not a failed call logged on every poll.
function filesOf($: EngineInterface): Files {
  return {
    list: async dir => {
      try {
        return (await $.fs.exists(dir)) ? (await $.fs.list(dir)).map(entry => entry.name) : []
      } catch {
        return []
      }
    },
    read: async path => {
      try {
        return (await $.fs.exists(path)) ? ((await $.fs.read(path)) as string) : undefined
      } catch {
        return undefined
      }
    },
  }
}

// The main checkout holds the thread markers, also when this session runs in a worktree. One short git call, killed by
// the engine past the timeout.
async function mainRootOf($: EngineInterface): Promise<string | undefined> {
  const git = await $.process.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], {
    timeoutMs: 5000,
  }).catch(() => ({ exitCode: 1, stdout: '' }))
  const commonDir = git.stdout.trim()
  return git.exitCode === 0 && commonDir.endsWith('/.git') ? commonDir.slice(0, -5) : undefined
}

// The decisions: wt_controls.py beside worker-control.py, found from this mod's own folder
// (<home>/mods/wt-pane -> <home>/hooks), not a hard-coded ~/.claude. A failure is an error the pane shows, never an
// empty list. local: the flow mode switch to check (wt_controls.py --local), its answer names the blocker.
async function fetchControls($: EngineInterface, mainRoot: string, local?: 'on' | 'off'): Promise<Controls> {
  const script = `${$.plugin.root}/../../hooks/worker/wt_controls.py`
  const ran = await $.process
    .run(['python3', script, mainRoot, ...(local ? ['--local', local] : [])], { timeoutMs: config.controls_timeout_seconds * 1000 })
    .catch((error: unknown) => ({ exitCode: -1, stdout: '', stderr: String(error) }))
  if (ran.exitCode !== 0) {
    return { controls: [], error: `wt_controls.py failed (exit ${ran.exitCode}): ${(ran.stderr ?? '').trim().slice(-160)}` }
  }
  return parseControls(ran.stdout)
}

async function loadConfig($: EngineInterface): Promise<void> {
  try {
    const file = JSON.parse((await filesOf($).read(`${$.plugin.root}/config.json`)) ?? '{}')
    config = {
      ...DEFAULTS,
      ...file,
      colors: { ...DEFAULTS.colors, ...file.colors },
      verbs: { ...DEFAULTS.verbs, ...file.verbs },
    }
  } catch {
    config = DEFAULTS
  }
}

// Ask the band to draw again (its answer is cached); a surface that can't is no reason to fail a toggle.
function redrawBand($: EngineInterface): void {
  try {
    $.ui.invalidate('ui.render')
  } catch {
    // no render surface
  }
}

// A planning session toasts each new event from <main>/.hook-only/events.jsonl and keeps
// it in the Notices list; it starts at the log's end, so only what happens from now on is toasted, but an empty list is
// filled with the last notices_max events first.
async function watchEvents($: EngineInterface): Promise<void> {
  eventsTimer?.cancel()
  eventsTimer = undefined
  const mainRoot = await mainRootOf($)
  if (!mainRoot) return
  const path = `${mainRoot}/.hook-only/events.jsonl`
  const files = filesOf($)
  const text = (await files.read(path)) ?? ''
  eventsSeen = text.length
  if ((await read($, noticesAtom)).items.length === 0) {
    const earlier = newEvents(text, 0).events.slice(-config.notices_max).map(noticeOf)
    await update($, noticesAtom, old => ({ ...addNotices(old, earlier, config.notices_max), unread: 0 }))
  }
  eventsTimer = $.clock.every(config.events_poll_seconds * 1000, () => {
    void files.read(path).then(async read2 => {
      const { events, seen } = newEvents(read2 ?? '', eventsSeen)
      eventsSeen = seen
      if (events.length === 0) return
      for (const event of events) toast($, toastOf(event), needsYou(event))
      await update($, noticesAtom, old => addNotices(old, events.map(noticeOf), config.notices_max))
      redrawBand($)
    })
  })
}

// `wt pane` typed or the band's button: close an open pane, else open it and start polling. The band's label follows
// at once (its answer is cached until asked to draw again).
async function togglePane($: EngineInterface): Promise<string> {
  let text: string
  if (await isPaneOpen($)) {
    await $.ui.close({ id: PANE })
    text = 'wt pane: closed'
  } else {
    const opened = await $.ui.open({ id: PANE, title: 'Workers' })
    await start($)
    text = opened.isPlaced ? 'wt pane: opened' : `wt pane: waiting for room (${opened.reason})`
  }
  redrawBand($)
  return text
}

async function isPaneOpen($: EngineInterface): Promise<boolean> {
  try {
    return (await $.ui.panes()).some(pane => pane.id === PANE)
  } catch {
    return false
  }
}

async function start($: EngineInterface) {
  stop()
  const mine = generation
  await loadConfig($)
  const mainRoot = await mainRootOf($)
  if (mine !== generation) return

  // The controls are asked for every controls_seconds, not every poll: one python start each time.
  let controlsAt = -Infinity
  let lastControls: Controls = { controls: [] }
  const refresh = async () => {
    const nowMs = await $.clock.now()
    if (mine !== generation) return
    if (!mainRoot) {
      await update($, view, old => ({ ...old, controls: [], nowMs, error: 'Not in a git checkout.' }))
      return
    }
    if (nowMs - controlsAt >= config.controls_seconds * 1000) {
      controlsAt = nowMs
      lastControls = await fetchControls($, mainRoot)
    }
    if (mine !== generation) return
    const rows = lastControls.controls
    anyRunning = rows.some(row => row.driver?.running === true)
    await update($, view, old => ({
      ...old,
      controls: rows,
      controlsError: lastControls.error,
      queue: lastControls.queue,
      planned: lastControls.planned,
      queueLimits: lastControls.queueLimits,
      flowMode: lastControls.flowMode,
      flowModeError: lastControls.flowModeError,
      nowMs,
      error: undefined,
    }))
    await update($, sent, old => settle(old, topic => markOf(rows.find(row => row.topic === topic)), nowMs))
  }
  await refresh()
  timers.push($.clock.every(config.poll_seconds * 1000, () => void refresh()))
  timers.push(
    $.clock.every(config.spinner_ms, () => {
      if (anyRunning) void update($, view, old => ({ ...old, tick: old.tick + 1 }))
    }),
  )
}

// A pressed button's prompt: the button turns busy at once (when track: it has a row to settle against); a refusal frees
// it and says why (the drop text). Every outcome goes to the Notices list too.
async function sendButton($: EngineInterface, topic: string, action: string, text: string, mark: string, track = true): Promise<void> {
  const at = await $.clock.now()
  if (track) {
    await update($, sent, old => [
      ...old.filter(item => item.topic !== topic),
      { topic, action, sinceMs: at, untilMs: at + config.pending_minutes * 60000, mark },
    ])
  }
  const note = async (line: string, kind: string, needs: boolean) => {
    toast($, line, needs)
    const stamp = new Date(await $.clock.now()).toISOString().slice(0, 19)
    await update($, noticesAtom, old => addNotices(old, [{ t: stamp, kind, topic, text: line, needs }], config.notices_max))
  }
  void $.prompt.submit({ text }).then(
    async result => {
      if (track) await update($, sent, old => old.filter(item => item.topic !== topic || sentOutcome(result.drop) !== 'refused'))
      if (sentOutcome(result.drop) === 'refused') {
        await note(`${text}: ${result.drop || 'not taken'}`, 'not-done', true)
      } else {
        await note(`${text}: sent`, 'sent', false)
      }
    },
    async (error: unknown) => {
      if (track) await update($, sent, old => old.filter(item => item.topic !== topic))
      await note(`${text}: not sent (${String(error)})`, 'not-done', true)
    },
  )
}

// `wt local [on|off]` (toggle: the pane's button): the drop text the person sees; never enters the session.
// The current mode is wt_controls.py's (homeconfig.flowMode, the same reader the hooks use), never read here.
async function switchLocal($: EngineInterface, command: LocalCommand | 'toggle', personal: boolean): Promise<string> {
  if (command !== 'show' && !personal) return 'wt local: only the person typing at the prompt can switch it'
  const mainRoot = await mainRootOf($)
  if (!mainRoot) return 'wt local: not in a git repo'
  const current = await fetchControls($, mainRoot)
  if (current.flowMode === undefined) {
    return `wt local: can't read the flow mode (${current.flowModeError ?? current.error ?? 'no answer'})`
  }
  const isOn = current.flowMode === 'local'
  const shown = isOn ? 'on (the main checkout branch is the source of truth, automatic merge)' : 'off (origin, PRs)'
  if (command === 'show') return `wt local: ${shown} (wt local on|off)`
  const want = command === 'toggle' ? !isOn : command === 'on'
  if (want === isOn) return `wt local: already ${shown}`
  const checked = await fetchControls($, mainRoot, want ? 'on' : 'off')
  if (checked.error) return `wt local: not switched: can't check (${checked.error})`
  if (checked.localBlocker) return `wt local: not switched: ${checked.localBlocker}`
  const path = `${mainRoot}/.hook-only/flow-mode`
  try {
    await $.fs.write(path, want ? 'local\n' : 'origin\n')
  } catch (error) {
    return `wt local: not switched: can't write ${path} (${String(error)})`
  }
  await update($, view, old => ({ ...old, flowMode: want ? 'local' : 'origin', flowModeError: undefined }))
  return want
    ? 'wt local: on — new topics use their configured target; running topics keep their mode'
    : 'wt local: off — new topics use origin and PRs; running topics keep their mode'
}

function noticeLabel(notices: Notices, waiting: number): string {
  return notices.open ? 'hide notices' : `notices${waiting ? ` · ${waiting} waiting` : ''}${notices.unread > 0 ? ` (${notices.unread} new)` : ''}`
}

function noticePanel($: EngineInterface, ui: ReturnType<EngineInterface['ui']['resolve']>, notices: Notices, controls: Control[]) {
  const { Box, Button, Text } = ui
  // Current questions come from driver status, not the event log. Keep them out of persisted notice history.
  const waiting = controls.filter(item => item.decision?.length)

  const toggleNotices = async () => {
    await update($, noticesAtom, old => ({ ...old, open: !old.open, unread: 0 }))
    redrawBand($)
  }

  return (
    <Box flexDirection="column">
      <Box flexDirection="row">
        <Button key="notices" onPress={() => void toggleNotices()}>
          <Text color={notices.unread > 0 ? 'yellow' : 'cyan'}>
            {noticeLabel(notices, waiting.length)}
          </Text>
        </Button>
      </Box>
      {/* nosemgrep: jsx-not-internationalized — this operator pane has no localization API; labels use English command vocabulary. */}
      {notices.open && waiting.length === 0 && notices.items.length === 0 && <Text dimColor>No notices yet.</Text>}
      {notices.open && waiting.map(item => (
        <Box key={`waiting-${item.topic}`} flexDirection="column">
          <Text bold>{item.topic}</Text>
          {item.decision?.map((question, index) => (
            <Text key={index} color="yellow">{question.name}: {question.text}</Text>
          ))}
        </Box>
      ))}
      {notices.open &&
        notices.items.map((item, index) => (
          <Text key={`notice-${index}`} color={item.needs ? 'yellow' : undefined}>
            {noticeLine(item)}
          </Text>
        ))}
    </Box>
  )
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await loadConfig($)
    try {
      await watchEvents($)
    } catch {
      // no toasts: the pane and the prompt hook still carry the events
    }
    // A reload keeps the pane up but drops the timers: start them again. A headless Claude role (`claude -p`) loads the mod
    // too and has no panes; nothing to do there.
    try {
      if ((await $.ui.panes()).some(pane => pane.id === PANE)) await start($)
    } catch {
      // no surface
    }
    return next(e)
  })

  on('prompt.submit', async ($, e, next) => {
    const local = localCommand(e.text)
    if (local) return { drop: await switchLocal($, local, isPersonal(e.origin)) }
    if (!TOGGLE.test(e.text)) return next(e)
    return { drop: await togglePane($) }
  })

  on('ui.close', async ($, e, next) => {
    if (e.id === PANE) {
      stop()
      redrawBand($) // the band's button reads "wt pane" again
    }
    return next(e)
  })

  // The band above the prompt: one `wt pane` button (and how many runs work and what is unread while the pane is
  // open), so the pane is a press away without typing. It yields to a survey. Terminal and desktop raise the band.
  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (e.props.hasSurvey || !config.band_toggle) return next(e)
    const { Box, Button, Text } = $.ui.resolve(e)
    const isOpen = await isPaneOpen($)
    const running = isOpen ? runningGraphs((await read($, view)).controls).length : 0
    const unread = (await read($, noticesAtom)).unread
    return (
      <Box flexDirection="row">
        <Button key="pane-toggle" onPress={() => void togglePane($).then(text => $.ui.toast(text))}>
          <Text color="cyan">{isOpen ? 'close wt pane' : 'wt pane'}</Text>
        </Button>
        {running > 0 && <Text dimColor> ▶ {running} running</Text>}
        {unread > 0 && <Text color="yellow"> · {unread} new notice{unread > 1 ? 's' : ''}</Text>}
      </Box>
    )
  })

  // A session that ends (exit, logout, deleted) stops polling and closes the pane. /clear ends the conversation with no
  // session.start after it while the pane stays up in the same process: keep polling there.
  on('session.end', async ($, e, next) => {
    if (e.reason !== 'clear') {
      stop()
      eventsTimer?.cancel()
      eventsTimer = undefined
      await $.ui.close({ id: PANE }).catch(() => undefined)
    }
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const ui = $.ui.resolve(e)
    const { Box, Button, Text } = ui
    // Only the terminal draws a Raster: elsewhere the desk gives way to the text lines. Asked of the surface, not the
    // table: another surface's table answers `'Raster' in ui` as well.
    const Raster = e.surface === 'terminal' && 'Raster' in ui ? ui.Raster : undefined
    const state = await read($, view)
    const spin = SPINNER[state.tick % SPINNER.length]
    const now = state.nowMs
    const rows = runningGraphs(state.controls)
    const active = new Set<Control>(rows)
    const inactive = state.controls.filter(item => !active.has(item) && (item.action || item.decision || item.merge || item.status_error))
    const chosen = await read($, tab)
    const row: Control | undefined = rows.find(item => item.driver.thread === chosen) ?? rows[0]
    const busy = await read($, sent)
    const held = await read($, armed)
    const notices = await read($, noticesAtom)
    const colorOf = (role: string) => hex(config.colors[role] ?? config.colors.other, 0x9aa0a6)
    const tabs = rows.map((item, index) => {
      return (
        <Button
          key={`tab-${item.driver.thread}`}
          hotkey={index < 9 ? String(index + 1) : undefined}
          onPress={() => void update($, tab, () => item.driver.thread)}
        >
          <Text color="cyan">{'▶'}</Text> <Text bold={item === row}>{item.topic}</Text>
        </Button>
      )
    })

    // The desk: one, for the run's agent that works now; the flow-judge figure under it only while its call runs.
    const scene = row ? sceneOf(row) : undefined
    const slot = slotFor(e.props.bodyColumns, 1)
    const isRoomy = fits(e.props.bodyColumns, 1)
    const working = scene?.role !== undefined
    const verb = scene?.tool ? (config.verbs[scene.tool] ?? config.idle_verb) : config.idle_verb
    const pose = working && scene?.lastMs !== undefined && now - scene.lastMs <= config.hold_seconds * 1000 ? 'type' : 'idle'
    const desk: Desk = { label: scene?.role ?? 'idle', color: colorOf(scene?.role ?? 'other'), state: working ? 'active' : 'pending', rounds: 0 }
    const seated: Seated[] = working && scene?.role ? [{ key: scene.role, desk: 0, color: colorOf(scene.role), pose, say: verb, isWarned: false }] : []
    const walker: Walker | undefined = scene?.judge
      ? { color: colorOf(JUDGE_ROLE), pose: 'idle', say: JUDGE_ROLE, isWarned: false, x: deskCentre(0, slot) }
      : undefined
    const drawn =
      Raster && isRoomy && row
        ? (() => {
            const picture = office([desk], seated, walker, slot, state.tick)
            return <Raster key={`office-${row.topic}`} columns={picture.columns} rows={picture.rows} cells={encode(picture.cells)} />
          })()
        : undefined

    const runLine = (item: Control, current: Scene | undefined) => {
      const driver = item.driver
      const started = current?.startedMs !== undefined && driver?.running === true ? ` · ${elapsed(now - current.startedMs)}` : ''
      return `${item.topic} · ${driver?.state ?? 'unknown'}${driver?.node ? ` at ${driver.node}` : ''}${started}`
    }

    const press = (item: Control, action: string, prompt: string) => async () => {
      const at = await $.clock.now()
      if ((await read($, sent)).some(entry => entry.topic === item.topic && at < entry.untilMs)) return
      const current = await read($, armed)
      if (pressOf(current, item.topic, action, at) === 'send') {
        await update($, armed, () => NONE)
        await sendButton($, item.topic, action, prompt, markOf(item) ?? '')
        return
      }
      await update($, armed, () => ({ topic: item.topic, action, untilMs: at + config.confirm_seconds * 1000 }))
      await update($, view, old => ({ ...old, nowMs: at }))
    }
    const isArmed = (item: Control, action: string) => held.topic === item.topic && held.action === action && now < held.untilMs

    const actionButton = (item: Control) => {
      const offer = buttonOf(item)
      if (!offer) return undefined
      const pending = busy.find(entry => entry.topic === item.topic && now < entry.untilMs)
      if (pending) return <Text dimColor>{pending.action}… (sent)</Text>
      const color = isArmed(item, offer.action) ? 'yellow' : offer.action === 'stop' ? 'red' : offer.action === 'merge' ? 'green' : 'cyan'
      return (
        <Button key={`ctl-${item.topic}-${offer.action}`} onPress={press(item, offer.action, offer.prompt)}>
          <Text color={color}>{label(offer.action, isArmed(item, offer.action))}</Text>
        </Button>
      )
    }
    const promoteButton = (item: Control) => {
      if (!item.promote) return undefined
      const pending = busy.find(entry => entry.topic === item.topic && now < entry.untilMs)
      if (pending) return undefined
      const color = isArmed(item, 'promote') ? 'yellow' : 'cyan'
      return (
        <Button key={`ctl-${item.topic}-promote`} onPress={press(item, 'promote', `wt queue first ${item.topic}`)}>
          <Text color={color}>{label('promote', isArmed(item, 'promote'))}</Text>
        </Button>
      )
    }
    // A wait: the question, and the typed command the answer takes (the pane has no text input: the button says so).
    const answer = (item: Control) => {
      if (!item.decision || item.decision.length === 0) return undefined
      const command = answerCommandOf(item)
      return (
        <Box flexDirection="column">
          {item.decision.map((question, index) => (
            <Text key={`ask-${item.topic}-${index}`} color="yellow">
              {question.name}: {question.text}
            </Text>
          ))}
          <Button key={`ctl-${item.topic}-answer`} onPress={() => toast($, `type: ${command} (the pane has no text input)`, true)}>
            {/* nosemgrep: jsx-not-internationalized — this operator pane has no localization API; labels use English command vocabulary. */}
            <Text color="cyan">answer: {command}</Text>
          </Button>
        </Box>
      )
    }

    // The flow mode switch: two presses within confirm_seconds, like the buttons; only the person can press a pane button.
    const isLocal = state.flowMode === 'local'
    const localLabel = state.flowModeError ? 'local: error' : state.flowMode === undefined ? 'local: ?' : `local: ${isLocal ? 'on' : 'off'}`
    const localArmed = held.topic === '' && held.action === 'local' && now < held.untilMs
    const pressLocal = async () => {
      const at = await $.clock.now()
      const current = await read($, armed)
      if (current.topic === '' && current.action === 'local' && at < current.untilMs) {
        await update($, armed, () => NONE)
        toast($, await switchLocal($, 'toggle', true))
      } else {
        await update($, armed, () => ({ topic: '', action: 'local', untilMs: at + config.confirm_seconds * 1000 }))
      }
      await update($, view, old => ({ ...old, nowMs: at }))
    }

    // Queue buttons: armed like the others (two presses), each sending a typed `wt queue ...` prompt to worker-control.py:
    // `queue <topic>` per planned topic, `queue all` in the planned order, `drop <topic>` per waiting item. A queue prompt
    // has no row to settle against, so it is not tracked as busy; its outcome goes to the Notices list.
    const pressQueue = (topic: string, action: string, text: string) => async () => {
      const at = await $.clock.now()
      const current = await read($, armed)
      if (current.topic === topic && current.action === action && at < current.untilMs) {
        await update($, armed, () => NONE)
        await sendButton($, topic, action, text, '', false)
        return
      }
      await update($, armed, () => ({ topic, action, untilMs: at + config.confirm_seconds * 1000 }))
      await update($, view, old => ({ ...old, nowMs: at }))
    }
    const queueButton = (topic: string, action: string, text: string, color: string) => (
      <Button key={`${action}-${topic || 'all'}`} onPress={pressQueue(topic, action, text)}>
        <Text color={held.topic === topic && held.action === action && now < held.untilMs ? 'yellow' : color}>
          {held.topic === topic && held.action === action && now < held.untilMs ? `confirm ${action}?` : action}
        </Text>
      </Button>
    )
    const queueRow = (item: QueueRow, index: number) => (
      <Box key={`qrow-${item.topic}`} flexDirection="row" flexWrap="wrap">
        <Text wrap="truncate-end" color={item.error ? 'red' : item.state === 'merged' ? 'green' : undefined}>
          {index + 1}. {item.topic} ·{' '}
          {item.error
            ? `error: ${item.error}`
            : item.state === 'waiting'
              ? `waiting: ${item.why ?? ''} `
              : `${item.state ?? '?'}${item.run ? ` (run ${item.run})` : ''}`}
        </Text>
        {item.state === 'waiting' && queueButton(item.topic, 'drop', `wt queue drop ${item.topic}`, 'red')}
      </Box>
    )
    const plannedRow = (item: PlannedRow) => (
      <Box key={`prow-${item.topic}`} flexDirection="row" flexWrap="wrap">
        <Text>
          {item.topic}
          {item.estUsd !== undefined ? ` · $${item.estUsd}` : ''}
          {item.after && item.after.length > 0 ? ` · after ${item.after.join(', ')}` : ''}{' '}
        </Text>
        {item.error ? <Text color="red">{item.error}</Text> : queueButton(item.topic, 'queue', `wt queue ${item.topic}`, 'cyan')}
      </Box>
    )
    const allText = queueAllText(state.planned ?? [])
    const queueLimits = queueLimitsText(state.queueLimits)
    const queued = state.queue ?? []
    const planned = state.planned ?? []

    return (
      <Box flexDirection="column">
        {state.error && <Text color="red">{state.error}</Text>}
        {!state.error && state.controlsError && <Text color="red">{state.controlsError}</Text>}
        {/* nosemgrep: jsx-not-internationalized — this operator pane has no localization API; labels use English command vocabulary. */}
        {!state.error && rows.length === 0 && <Text dimColor>No running graph.</Text>}
        {rows.length > 0 && (
          <Box flexDirection="row" flexWrap="wrap">
            {tabs}
          </Box>
        )}
        {row && (
          <Box flexDirection="column">
            <Text bold>
              {spin} {runLine(row, scene)}
            </Text>
            {drawn}
            {!drawn && (
              <Text dimColor wrap="truncate-end">
                {working ? `${scene?.role}${scene?.tool ? ` · ${scene.tool}` : ''}` : 'no agent at work'}
                {scene?.judge ? ' · flow-judge runs' : ''}
              </Text>
            )}
            {row.human?.line && <Text dimColor>{row.human.line}</Text>}
            {row.why && <Text dimColor wrap="truncate-end">{row.why}</Text>}
            {row.status_error && <Text color="red">{row.status_error}</Text>}
            {answer(row)}
            {/* nosemgrep: jsx-not-internationalized — this operator pane has no localization API; labels use English command vocabulary. */}
            {row.merge && (
              <Text color="yellow" wrap="truncate-end">
                held merge: {row.merge.reason}
              </Text>
            )}
            <Box flexDirection="row" flexWrap="wrap">
              {actionButton(row)}
              {promoteButton(row)}
            </Box>
          </Box>
        )}
        {!state.error && (
          <Box flexDirection="column">
            <Box flexDirection="row" flexWrap="wrap">
              {/* nosemgrep: jsx-not-internationalized — this operator pane has no localization API; labels use English command vocabulary. */}
              <Text dimColor>Controls · </Text>
              <Button key="local" onPress={() => void pressLocal()}>
                <Text color={localArmed ? 'yellow' : state.flowModeError ? 'red' : isLocal ? 'green' : undefined}>
                  {localArmed ? `confirm local ${isLocal ? 'off' : 'on'}?` : localLabel}
                </Text>
              </Button>
              {state.flowModeError && <Text color="red"> {state.flowModeError}</Text>}
            </Box>
            {inactive.map(item => (
              <Box key={`inactive-${item.topic}`} flexDirection="column">
                <Text>{item.topic} · {item.status_error ?? item.merge?.reason ?? item.driver?.state}</Text>
                {answer(item)}
                {actionButton(item)}
              </Box>
            ))}
            {/* nosemgrep: jsx-not-internationalized — this operator pane has no localization API; labels use English command vocabulary. */}
            {queued.length > 0 && <Text dimColor>Queue (wt queue)</Text>}
            {(queued.length > 0 || planned.length > 0) && queueLimits && <Text dimColor>{queueLimits}</Text>}
            {queued.map(queueRow)}
            {planned.length > 0 && (
              <Box flexDirection="row" flexWrap="wrap">
                {/* nosemgrep: jsx-not-internationalized — this operator pane has no localization API; labels use English command vocabulary. */}
                <Text dimColor>Planned (plans/queue) </Text>
                {allText && queueButton('', 'queue all', allText, 'cyan')}
              </Box>
            )}
            {planned.map(plannedRow)}
          </Box>
        )}
        {noticePanel($, ui, notices, state.controls)}
      </Box>
    )
  })
}
