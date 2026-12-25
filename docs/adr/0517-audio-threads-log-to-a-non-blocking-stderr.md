# ADR-0517: Audio threads log to a non-blocking stderr

- **Date:** 2026-12-25
- **Status:** Accepted. Supersedes the `send_drop_counted` shape of
  [ADR-0254](0254-runtime-buffers-are-bounded-and-drop-and-count.md) (decision item 2, the part that
  [ADR-0266](0266-fan-in-publishes-only-evidence-that-has-a-reader.md) kept). The rest of ADR-0254
  stands.
- **Context:** A `write(2)` to the journal socket can block, and the mixer thread of fan-in must not
  wait for journald. So fan-in sent typed events to a writer thread over a bounded channel and counted
  the refused ones. That took one enum variant and one format arm for each line, and it was only half
  done: other lines of the same thread, and every line of the outputd DAC loop, used the blocking
  write.
- **Decision:** The logger that both daemons install does not wait, so an audio thread logs in place.
  - A line below error level goes out with `send(2)` and `MSG_DONTWAIT`. When the socket's buffer is
    full the line is lost, and the next line that goes out is preceded by
    `event=journal.lines_lost count=N`.
  - An error line is a blocking write. The last line before a fatal exit is an error line, a panic
    message or the error that `main` returns; the last two do not go through the logger. An audio
    loop logs at error level only when it has ended.
  - The flag is set for each call. `O_NONBLOCK` on the descriptor would also make a panic message
    droppable.
  - The line renders into a buffer that the thread keeps, and the logger takes no lock. A log line on
    an audio thread must not build a `String`.
  - There is no queue, no writer thread and no flush at exit.
- **Consequences:**
  - The typed event layer, its thread, its channel and the STATUS counters `output.ring.stall_log_dropped`
    and `tts.log_dropped` are deleted. No program read the counters; the journal has the count.
  - The render of a line moves to the audio thread. Lines there are edge-triggered or rate-limited.
  - The kernel still allocates the socket buffer in the call. Under memory pressure that can take
    time, as it did for the lines that were written directly before.
  - macOS ignores `MSG_DONTWAIT` on a send, so the test of a full socket runs on Linux only.
  - Rejected: one queue and one writer thread for both daemons. It needs a flush at exit and in the
    panic hook, and a line still in the queue at an abort is lost.
