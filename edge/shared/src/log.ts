/**
 * Structured logging: one JSON object per line on stdout.
 *
 * Edge Compute captures stdout as runtime logs (`telnyx-edge logs <func>`,
 * `telnyx-edge actors logs Device`), and `log-export` forwards the same lines
 * as OTLP, so a JSON line is queryable everywhere without a logging library.
 *
 * Rule: log identifiers and outcomes, never payloads or secrets.
 */

export type LogLevel = "info" | "warn" | "error";
export type LogFields = Record<string, unknown>;
export type Logger = (level: LogLevel, evt: string, fields?: LogFields) => void;

export function makeLogger(component: string, sink: (line: string) => void = console.log): Logger {
  return (level, evt, fields = {}) => {
    sink(JSON.stringify({ ts: new Date().toISOString(), level, component, evt, ...fields }));
  };
}

export const silentLogger: Logger = () => {};
