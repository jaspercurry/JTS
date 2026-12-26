// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Pair-balance save state for /sound/pair/: drag changes are saved live, overlapping drags
// queue one latest save, and a final failed save restores the last backend-confirmed value.

import { balanceTrimRequest, clampBalanceDb } from "./grouping-view.js";

const COMMIT_DELAY_MS = 150;

function rejectedResponseError(data) {
  const err = new Error((data && data.error) || "server rejected balance");
  err.body = data;
  return err;
}

export function createPairBalanceController({
  readValue, reflectBalance, postTrim, setStatus, applyMessage, describeFailure, logError,
  timers = globalThis,
}) {
  let saving = false;
  let dirty = false;
  let queued = false;
  let timer = null;
  let confirmedDb = 0;

  function clearTimer() {
    if (timer !== null) timers.clearTimeout(timer);
    timer = null;
  }

  async function commit() {
    clearTimer();
    queued = true;
    if (saving) return;

    const request = balanceTrimRequest(readValue());
    queued = false;
    dirty = true;
    saving = true;
    setStatus("Applying...");
    try {
      const data = await postTrim(request);
      if (!data || data.ok === false) {
        throw rejectedResponseError(data);
      }
      const { balance } = data;
      confirmedDb = clampBalanceDb(balance && typeof balance.balance_db === "number"
        ? balance.balance_db
        : request.balance_db);
      if (!queued) {
        reflectBalance(confirmedDb);
        dirty = false;
        setStatus(applyMessage(data, balance));
      }
    } catch (error) {
      logError(error);
      if (!queued) {
        reflectBalance(confirmedDb);
        dirty = false;
        setStatus(
          "Couldn't apply balance; restored saved value - "
          + describeFailure(error),
        );
      }
    } finally {
      saving = false;
      if (queued) {
        return commit();
      }
    }
  }

  function input(value) {
    reflectBalance(value);
    setStatus("");
    dirty = true;
    queued = true;
    if (saving) return;
    clearTimer();
    timer = timers.setTimeout(() => {
      timer = null;
      void commit();
    }, COMMIT_DELAY_MS);
  }

  function reset() {
    reflectBalance(0);
    return commit();
  }

  function syncConfirmed(value) {
    confirmedDb = clampBalanceDb(value);
    if (!saving && !dirty) {
      reflectBalance(confirmedDb);
      setStatus("");
    }
  }

  return { change: commit, input, reset, syncConfirmed };
}
