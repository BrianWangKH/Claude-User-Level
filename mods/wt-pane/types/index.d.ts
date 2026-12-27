// What the pane draws: each topic's driver run, from the driver's status --json (through wt_controls.py), rebuilt on every poll.

// What a pane button can send for a topic: always the prompt `wt <action> <topic>`.
export type Action = 'launch' | 'resume' | 'stop'

// The driver's status --json of a topic's run (driver/minor_fix_run.py, through wt_controls.py "driver"): state is
// running, waiting, stopped, ended or not-started; node is the graph node the run is at; last_events are the newest
// progress records (graph node start and end, and the roles' tool calls and results, per driver_status_last_events_count).
// merge_held: the stop is a held merge the person approves; started_at: the run's first record's time (seconds, or null);
// queue: the place in the merge queue ({position, length}, 1 is the head), or null.
export type DriverRun = {
  thread: string
  topic: string
  state: string
  running: boolean
  waiting_for?: string | null
  node?: string | null
  rounds: number
  planning_rounds?: number
  implementation_rounds?: number
  repairs?: number
  judge_calls: number
  outcome?: string | null
  message?: string | null
  merge_held?: boolean
  started_at?: number | null
  queue?: { position: number; length?: number } | null
  last_events: Record<string, unknown>[]
  environment?: { status: string; commands: string[] } // a stop of the environment tests, with what the person can type for it
}

// One thing the run waits for, with the question or reason the driver gave (wt_controls.py "decision").
export type DecisionItem = { name: string; text: string }

export type Control = {
  topic: string
  held: boolean // an agent-guard ALERT or HOLD the person has not decided (wt_controls.py "held")
  action?: Action // absent: nothing to send (why says what is missing)
  why?: string
  decision?: DecisionItem[] // what a wait is waiting for
  merge?: { reason: string; files: string[] } // a held merge: the person approves it (`wt merge`)
  promote?: { position: number; length?: number } // queued behind the head: `wt queue first` moves it up
  phase?: string // the driver's phase: running, waiting, ended, none, unknown (wt_controls.py "phase")
  driver?: DriverRun // the driver's status of the run (wt_controls.py "driver"): the desk and the elapsed time come from it
  human?: { line: string } // the person's line for the run
  status_error?: string // why the run state couldn't be read (wt_controls.py "status_error")
}

// A pressed button waiting for its outcome: it reads busy and ignores presses until untilMs, or until the topic's
// row changes (mark: the row's state at the press).
export type Pending = { topic: string; action: string; sinceMs: number; untilMs: number; mark: string }

// A button pressed once, waiting for its second press (confirm_seconds); topic '' for none.
export type Armed = { topic: string; action: string; untilMs: number }

// One event (or a refused press) kept for the Notices list; needs: the person must act.
export type Notice = { t: string; kind: string; topic: string; text: string; needs: boolean }

// The Notices list: newest first; unread counts what arrived while it was closed.
export type Notices = { items: Notice[]; unread: number; open: boolean }

// A topic the planning session wrote to plans/queue/ and nobody queued yet (wt_queue.py planned): the pane's `queue`
// button sends `wt queue <topic>`. A spec that doesn't check out comes with its error.
export type PlannedRow = { topic: string; order?: number; after?: string[]; estUsd?: number; error?: string }

// One item of the queue (wt_queue.py status): waiting (why), started (its run), merged, or the error that stopped it.
export type QueueRow = { topic: string; state?: 'waiting' | 'started' | 'merged'; why?: string; run?: number; error?: string }

// Where an effective queue limit comes from: home.json, local.json, or home.json because local.json's value is invalid.
export type LimitSource = 'home' | 'local' | 'home (local invalid)'

// The queue's effective limits (wt_controls.py "queue_limits"): busy workers and summed estimates in USD.
export type QueueLimits = { workers?: number; usd?: number; source: { workers?: LimitSource; usd?: LimitSource } }

// The flow mode wt_controls.py reports (homeconfig.flowMode).
export type FlowMode = 'origin' | 'local'

export type View = {
  controls: Control[]
  controlsError?: string // wt_controls.py failed or printed another schema: shown above the rows
  queue?: QueueRow[]
  planned?: PlannedRow[]
  queueLimits?: QueueLimits
  flowMode?: FlowMode // undefined until wt_controls.py answered
  flowModeError?: string
  error?: string
  nowMs: number
  tick: number
}

declare module 'claude-code' {
  interface PluginState {
    'wt-pane': {
      view: Shaped<View>
      tab: Shaped<string>
      armed: Shaped<Armed>
      notices: Shaped<Notices>
      pending: Shaped<Pending[]>
    }
  }
}
