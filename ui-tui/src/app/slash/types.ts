import type { MutableRefObject } from 'react'

import type { SlashHandlerContext, UiState } from '../interfaces.js'

export interface SlashRunCtx extends SlashHandlerContext {
  /** Queue the command's whole argument as the next prompt. */
  enqueueArgument: (arg: string) => void
  /** Make the command's whole argument the composer's draft, with what of it was typed. */
  draftArgument: (arg: string) => void
  flight: number
  guarded: <T>(fn: (r: T) => void) => (r: null | T) => void
  guardedErr: (e: unknown) => void
  /** False for a command this TUI cannot run (`tuiOffersSlashCommand`): listings leave it out. */
  offers: (command: string) => boolean
  /** A recognized command Ink runs itself calls this once it ran (`command.observe`, so the gateway
   *  fires `pre_command`); never on a refusal or a forward. Absent off a typed command. */
  ran?: () => void
  sid: null | string
  slashFlightRef: MutableRefObject<number>
  stale: () => boolean
  ui: UiState
}

export interface SlashCommand {
  aliases?: string[]
  /** The bare command is the owner's: the handler forwards it to slash.exec (`/pet` toggles the pet
   *  there; only `/pet list` is Ink's own), so it is offered only where the owner runs it. */
  forwardsBare?: boolean
  help?: string
  /** With `forwardsBare`: the first arguments Ink runs itself (`/pet list`), the only ones completion
   *  offers where the owner refuses the command (every other `/pet` form, `hatch` included). */
  localArgs?: readonly string[]
  name: string
  run: (arg: string, ctx: SlashRunCtx, cmd: string) => void
  usage?: string
}
