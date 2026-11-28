/**
 * MCP progress notifications (`notifications/progress`), best-effort.
 *
 * A client that wants progress puts `_meta.progressToken` on its request; the SDK hands the
 * handler `extra.sendNotification`, which routes the notification to that request (over
 * Streamable HTTP: the request's own SSE stream). The spec requires `progress` to increase
 * with every notification and forbids notifications after the response, so a reporter is
 * used only while its request is still open (a long call running inline, or job_status
 * waiting). Errors are swallowed: progress must never fail the call.
 */

type ProgressToken = string | number;

interface ExtraLike {
  _meta?: { progressToken?: ProgressToken };
  sendNotification?: (notification: any) => Promise<void>;
  signal?: AbortSignal;
}

export class ProgressReporter {
  private last = Number.NEGATIVE_INFINITY;
  private lastMessage: string | undefined;
  private mode: "fraction" | "elapsed" | undefined;
  /** Notifications sent (for tests and logs). */
  sent = 0;

  private constructor(
    private readonly token: ProgressToken,
    private readonly send: (notification: any) => Promise<void>,
  ) {}

  /** A reporter for the request `extra` belongs to, when the client asked for progress. */
  static from(extra: unknown): ProgressReporter | undefined {
    const e = extra as ExtraLike | undefined;
    const token = e?._meta?.progressToken;
    if ((typeof token !== "string" && typeof token !== "number") || !e?.sendNotification) {
      return undefined;
    }
    const send = e.sendNotification.bind(e);
    return new ProgressReporter(token, send);
  }

  /** A job's own fraction (0..1) and message, as progress out of total 1. */
  async fraction(value: number, message?: string): Promise<void> {
    if (this.mode === "elapsed") {
      // Started as a heartbeat (no fraction then): progress may not jump back to 0..1.
      return this.elapsed(undefined, message);
    }
    this.mode = "fraction";
    let progress = Math.min(Math.max(value, 0), 1);
    if (progress <= this.last) {
      if (message === this.lastMessage) return;
      progress = this.last + 1e-4; // a new message: progress must still increase
      if (progress > 1) return;
    }
    await this.emit(progress, 1, message);
  }

  /** A heartbeat for work with no known fraction: progress = seconds elapsed. */
  async elapsed(seconds: number | undefined, message?: string): Promise<void> {
    if (this.mode === "fraction") {
      return; // the job reports a fraction; a heartbeat would break monotonicity
    }
    this.mode = "elapsed";
    let progress = seconds ?? Math.max(this.last, 0) + 1;
    if (progress <= this.last) progress = this.last + 0.1;
    await this.emit(Math.round(progress * 10) / 10, undefined, message);
  }

  private async emit(progress: number, total: number | undefined, message?: string) {
    this.last = progress;
    this.lastMessage = message;
    try {
      await this.send({
        method: "notifications/progress",
        params: {
          progressToken: this.token,
          progress,
          ...(total !== undefined ? { total } : {}),
          ...(message ? { message } : {}),
        },
      });
      this.sent += 1;
    } catch {
      // best-effort: a closed stream or a client without progress support
    }
  }
}
