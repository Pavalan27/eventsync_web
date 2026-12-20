/* EventSync Real-Time SSE Client, Stale Monitor & Retry-Safe Request Helpers */
(function () {
  "use strict";

  const body = document.body;
  const isAuthenticated = body.dataset.authenticated === "1";
  const staleThresholdSec = parseInt(body.dataset.staleThreshold || "25", 10);

  const livePill = document.getElementById("live-pill");
  const liveLabel = document.getElementById("live-label");
  const lastSyncEl = document.getElementById("last-sync-text");
  const staleBanner = document.getElementById("stale-banner");
  const staleReasonEl = document.getElementById("stale-reason");
  const reconnectBtn = document.getElementById("reconnect-sse-btn");
  const toastStack = document.getElementById("toast-stack");

  let eventSource = null;
  let lastSuccessfulUpdateMs = Date.now();
  let connectionState = "connecting";

  window.EventSync = {
    getCsrfToken: function () {
      const meta = document.querySelector('meta[name="csrf-token"]');
      return meta ? meta.getAttribute("content") : "";
    },
    uuidv4: function () {
      if (window.crypto && typeof window.crypto.randomUUID === "function") {
        return window.crypto.randomUUID();
      }
      return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
        const r = (Math.random() * 16) | 0;
        const v = c === "x" ? r : (r & 0x3) | 0x8;
        return v.toString(16);
      });
    },
    toast: function (message, tone) {
      if (!toastStack) return;
      const el = document.createElement("div");
      el.className = "toast " + (tone || "");
      el.textContent = message;
      toastStack.appendChild(el);
      setTimeout(function () {
        el.remove();
      }, 4500);
    },
    onLiveUpdate: null,
  };

  function formatUtcTime(isoStr) {
    if (!isoStr) {
      return new Date().toLocaleTimeString();
    }
    const d = new Date(isoStr);
    if (isNaN(d.getTime())) return isoStr;
    return d.toLocaleTimeString();
  }

  function markUpdated(serverTimeIso) {
    lastSuccessfulUpdateMs = Date.now();
    if (lastSyncEl) {
      lastSyncEl.textContent = "Last update: " + formatUtcTime(serverTimeIso);
      lastSyncEl.title = serverTimeIso || new Date().toISOString();
    }
    setConnectionState("connected", "");
  }

  function setConnectionState(state, reason) {
    connectionState = state;
    if (livePill && liveLabel) {
      livePill.classList.remove("connected", "reconnecting", "stale");
      if (state === "connected") {
        livePill.classList.add("connected");
        liveLabel.textContent = "Live SSE";
      } else if (state === "reconnecting") {
        livePill.classList.add("reconnecting");
        liveLabel.textContent = "Reconnecting...";
      } else {
        livePill.classList.add("stale");
        liveLabel.textContent = "Disconnected / Stale";
      }
    }
    if (staleBanner) {
      if (state === "stale") {
        staleBanner.classList.add("visible");
        if (staleReasonEl && reason) {
          staleReasonEl.textContent = reason;
        }
      } else {
        staleBanner.classList.remove("visible");
      }
    }
  }

  function fetchSummarySnapshot() {
    const params = new URLSearchParams(window.location.search);
    const qs = new URLSearchParams();
    if (params.get("event_id")) qs.set("event_id", params.get("event_id"));
    if (params.get("status")) qs.set("status", params.get("status"));
    if (params.get("q")) qs.set("q", params.get("q"));
    const url = "/api/summary" + (qs.toString() ? "?" + qs.toString() : "");

    fetch(url, { headers: { Accept: "application/json" } })
      .then(function (r) {
        if (!r.ok) throw new Error("Summary HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        markUpdated(data.server_time);
        applySummaryToDom(data);
        if (typeof window.EventSync.onLiveUpdate === "function") {
          window.EventSync.onLiveUpdate(data);
        }
      })
      .catch(function () {
        setConnectionState(
          "stale",
          "Unable to reach /api/summary. Counts shown below may be out of date."
        );
      });
  }

  function applySummaryToDom(data) {
    if (!data || !data.totals) return;

    const map = {
      "kpi-open-sessions": data.totals.open_sessions,
      "kpi-total-checked-in": data.totals.total_checked_in,
      "kpi-total-capacity": data.totals.total_capacity,
      "kpi-remaining-seats": data.totals.remaining_seats,
      "kpi-reconciled-rows": data.totals.reconciled_checkin_rows,
    };
    Object.keys(map).forEach(function (id) {
      const el = document.getElementById(id);
      if (el) el.textContent = map[id];
    });

    if (Array.isArray(data.sessions)) {
      data.sessions.forEach(function (s) {
        const card = document.querySelector('[data-session-id="' + s.id + '"]');
        if (card) {
          const countEl = card.querySelector("[data-session-count]");
          const remEl = card.querySelector("[data-session-remaining]");
          const barEl = card.querySelector("[data-session-progress]");
          const badgeEl = card.querySelector("[data-session-status-badge]");
          if (countEl) {
            countEl.textContent = s.checked_in_count + " / " + s.max_seats;
          }
          if (remEl) {
            remEl.textContent = s.remaining_seats + " seats left (" + s.occupancy_pct + "%)";
          }
          if (barEl) {
            barEl.style.width = Math.min(100, s.occupancy_pct) + "%";
            barEl.classList.remove("full", "high");
            if (s.is_full) barEl.classList.add("full");
            else if (s.occupancy_pct >= 80) barEl.classList.add("high");
          }
          if (badgeEl) {
            badgeEl.textContent = s.is_full && s.status === "open" ? "FULL" : s.status.toUpperCase();
            badgeEl.className = "badge " + (s.is_full ? "badge-danger" : s.status === "open" ? "badge-success" : "badge-neutral");
          }
        }
        // Also update select options on kiosk page
        const opt = document.querySelector('#kiosk-session option[value="' + s.id + '"]');
        if (opt) {
          opt.textContent =
            s.code +
            " — " +
            s.title +
            " (" +
            s.checked_in_count +
            "/" +
            s.max_seats +
            " seats, " +
            s.status.toUpperCase() +
            ")";
        }
      });
    }

    const recentList = document.getElementById("live-recent-checkins");
    if (recentList && Array.isArray(data.recent_checkins)) {
      if (data.recent_checkins.length === 0) {
        recentList.innerHTML = '<tr><td colspan="5" class="muted">No check-ins recorded yet.</td></tr>';
      } else {
        recentList.innerHTML = data.recent_checkins
          .map(function (c) {
            return (
              "<tr>" +
              '<td class="mono">' + escapeHtml(c.checkin_ref) + "</td>" +
              '<td class="mono">' + escapeHtml(c.session_code) + "</td>" +
              '<td><strong class="mono">' + escapeHtml(c.student_ref) + "</strong></td>" +
              "<td>" + escapeHtml(c.kiosk_label) + "</td>" +
              '<td class="mono">' + escapeHtml(formatUtcTime(c.checked_in_at)) + "</td>" +
              "</tr>"
            );
          })
          .join("");
      }
    }
  }

  function escapeHtml(str) {
    if (str === null || str === undefined) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function connectSse() {
    if (!isAuthenticated || typeof EventSource === "undefined") return;
    if (eventSource) {
      eventSource.close();
    }
    setConnectionState("reconnecting", "");
    eventSource = new EventSource("/api/stream");

    eventSource.addEventListener("connected", function (e) {
      try {
        const data = JSON.parse(e.data);
        markUpdated(data.server_time);
      } catch (_) {
        markUpdated();
      }
    });

    eventSource.addEventListener("heartbeat", function (e) {
      try {
        const data = JSON.parse(e.data);
        markUpdated(data.server_time);
      } catch (_) {
        markUpdated();
      }
    });

    ["checkin_created", "session_updated", "event_created", "code_issued", "code_revoked"].forEach(
      function (evtName) {
        eventSource.addEventListener(evtName, function (e) {
          try {
            const envelope = JSON.parse(e.data);
            markUpdated(envelope.server_time);
            if (evtName === "checkin_created" && envelope.payload && envelope.payload.checkin) {
              const c = envelope.payload.checkin;
              window.EventSync.toast(
                "Check-in: " + c.student_ref + " -> " + c.session_code + " (" + c.kiosk_label + ")",
                "success"
              );
            }
          } catch (_) {
            markUpdated();
          }
          fetchSummarySnapshot();
        });
      }
    );

    eventSource.onerror = function () {
      if (connectionState !== "stale") {
        setConnectionState(
          "reconnecting",
          "Live stream interrupted; attempting automatic reconnect."
        );
      }
    };
  }

  // Live countdown ticker for short-lived participant codes
  function updateCountdowns() {
    const els = document.querySelectorAll("[data-expires-at]");
    const nowMs = Date.now();
    els.forEach(function (el) {
      const iso = el.getAttribute("data-expires-at");
      const status = el.getAttribute("data-base-status");
      if (!iso) return;
      if (status === "revoked") {
        el.textContent = "REVOKED";
        return;
      }
      const expMs = Date.parse(iso);
      const diffSec = Math.floor((expMs - nowMs) / 1000);
      if (diffSec <= 0) {
        el.textContent = "EXPIRED (" + Math.abs(diffSec) + "s ago)";
        el.classList.remove("badge-success");
        el.classList.add("badge-danger");
      } else {
        const m = Math.floor(diffSec / 60);
        const s = diffSec % 60;
        el.textContent = (m > 0 ? m + "m " : "") + s + "s left";
      }
    });
  }

  if (isAuthenticated) {
    connectSse();
    setInterval(function () {
      const ageSec = (Date.now() - lastSuccessfulUpdateMs) / 1000;
      if (ageSec > staleThresholdSec) {
        setConnectionState(
          "stale",
          "No server heartbeat or update received for " +
            Math.floor(ageSec) +
            "s. Check network/server status."
        );
      }
    }, 3000);
  }

  if (reconnectBtn) {
    reconnectBtn.addEventListener("click", function () {
      fetchSummarySnapshot();
      connectSse();
    });
  }

  setInterval(updateCountdowns, 1000);
  updateCountdowns();
})();
