// Builds what the pane draws for one topic from its driver status (wt_controls.py "driver", the driver's status --json):
// the one desk (the agent of the run that works now), the flow-judge figure (only while a flow-judge call runs) and the
// elapsed time. No drawing and no `$` here, so tests feed it plain rows.

import type { Control } from '../types'

export type Files = {
  list: (dir: string) => Promise<string[]>
  read: (path: string) => Promise<string | undefined>
}

// The role of the flow-judge: its figure stands under the desk only while a flow-judge call runs.
export const JUDGE_ROLE = 'flow-judge'

// What the desk shows: the role that works now (role, its last tool call and when), whether a flow-judge call runs,
// the graph node the run is at, and the run's start (ms). Nothing but the run's own progress records is read.
export type Scene = {
  role?: string
  tool?: string
  lastMs?: number
  judge: boolean
  node?: string
  startedMs?: number
}

type Open = { tool?: string; lastMs?: number }

// The scene of a topic's run. A run that is not running has no desk and no judge: its progress records say what was
// done, not what is done now. A role's result closes it; the newest role still open that is not the flow-judge works
// at the desk. Graph records (they carry a node) are the run's own and never a role.
export function sceneOf(control: Control): Scene {
  const driver = control.driver
  const startedMs = typeof driver?.started_at === 'number' ? driver.started_at * 1000 : undefined
  if (!driver) return { judge: false, startedMs }
  if (!driver.running) return { judge: false, node: driver.node ?? undefined, startedMs }
  const open = new Map<string, Open>()
  for (const event of driver.last_events ?? []) {
    if (event.node !== undefined || typeof event.role !== 'string' || event.role === '') continue
    const previous = open.get(event.role)
    open.delete(event.role) // a role's newest record moves it to the end: the last one is the one working now
    if (event.event === 'result') continue
    const at = typeof event.ts === 'number' ? event.ts * 1000 : undefined
    open.set(event.role, { tool: typeof event.name === 'string' ? event.name : previous?.tool, lastMs: at ?? previous?.lastMs })
  }
  let agent: [string, Open] | undefined
  for (const entry of open) if (entry[0] !== JUDGE_ROLE) agent = entry
  return {
    role: agent?.[0],
    tool: agent?.[1].tool,
    lastMs: agent?.[1].lastMs,
    judge: open.has(JUDGE_ROLE),
    node: driver.node ?? undefined,
    startedMs,
  }
}

// The plain elapsed counter: m:ss, or h:mm:ss from an hour on.
export function elapsed(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000))
  const two = (n: number) => String(n).padStart(2, '0')
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  const seconds = total % 60
  return hours > 0 ? `${hours}:${two(minutes)}:${two(seconds)}` : `${two(minutes)}:${two(seconds)}`
}
