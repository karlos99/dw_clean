(function () {
    const cfg = window.IDLE_LOGOUT_CONFIG;
    if (!cfg || !cfg.enabled) {
        return;
    }

    const timeoutMs = Math.max(60000, Number(cfg.timeoutMs) || 300000);
    const warnMs = Math.min(timeoutMs - 1000, Math.max(5000, Number(cfg.warnMs) || 30000));
    const touchUrl = cfg.touchUrl;
    const touchMinGapMs = 60000;

    const modal = document.getElementById('idle-logout-modal');
    const countdownEl = document.getElementById('idle-logout-countdown');
    const liveEl = document.getElementById('idle-logout-live');
    const stayBtn = document.getElementById('idle-logout-stay');
    const logoutNowBtn = document.getElementById('idle-logout-now');
    const logoutForm = document.getElementById('idle-logout-form');

    let warnTimer = null;
    let logoutTimer = null;
    let tickTimer = null;
    let deadline = 0;
    let lastTouchSent = 0;
    let modalOpen = false;

    function getCsrfToken() {
        const match = document.cookie.match(/csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : (cfg.csrfToken || '');
    }

    function sendTouch() {
        const now = Date.now();
        if (now - lastTouchSent < touchMinGapMs) {
            return;
        }
        lastTouchSent = now;
        fetch(touchUrl, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'X-CSRFToken': getCsrfToken(),
                'Content-Type': 'application/json',
            },
            body: '{}',
        }).then(function (res) {
            if (res.status === 401) {
                onSessionExpiredFromServer();
            }
        }).catch(function () { /* ignore */ });
    }

    function hideModal() {
        if (!modal) {
            return;
        }
        modal.classList.add('hidden');
        modal.classList.remove('flex');
        modalOpen = false;
        if (tickTimer) {
            clearInterval(tickTimer);
            tickTimer = null;
        }
    }

    function showModal(remainingSec) {
        if (!modal || !countdownEl) {
            return;
        }
        modalOpen = true;
        modal.classList.remove('hidden');
        modal.classList.add('flex');
        countdownEl.textContent = String(remainingSec);
        if (liveEl) {
            liveEl.textContent = 'Signing out in ' + remainingSec + ' seconds.';
        }
        if (tickTimer) {
            clearInterval(tickTimer);
        }
        tickTimer = setInterval(function () {
            const left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
            countdownEl.textContent = String(left);
            if (liveEl) {
                liveEl.textContent = left > 0
                    ? 'Signing out in ' + left + ' seconds.'
                    : 'Signing out now.';
            }
            if (left <= 0) {
                clearInterval(tickTimer);
                tickTimer = null;
            }
        }, 1000);
        stayBtn && stayBtn.focus();
    }

    function submitLogout() {
        hideModal();
        if (logoutForm) {
            logoutForm.submit();
            return;
        }
        window.location.href = cfg.homeUrl || '/';
    }

    function onSessionExpiredFromServer() {
        hideModal();
        window.location.href = cfg.homeUrl || '/';
    }

    function clearTimers() {
        if (warnTimer) {
            clearTimeout(warnTimer);
            warnTimer = null;
        }
        if (logoutTimer) {
            clearTimeout(logoutTimer);
            logoutTimer = null;
        }
        hideModal();
    }

    function scheduleIdle() {
        clearTimers();
        const warnAt = timeoutMs - warnMs;
        deadline = Date.now() + timeoutMs;

        warnTimer = setTimeout(function () {
            const remainingSec = Math.ceil(warnMs / 1000);
            showModal(remainingSec);
        }, warnAt);

        logoutTimer = setTimeout(function () {
            submitLogout();
        }, timeoutMs);
    }

    function onActivity() {
        if (modalOpen) {
            return;
        }
        scheduleIdle();
        sendTouch();
    }

    function onStaySignedIn() {
        hideModal();
        scheduleIdle();
        sendTouch();
        lastTouchSent = 0;
        sendTouch();
    }

    const events = ['pointerdown', 'keydown', 'scroll', 'touchstart'];
    events.forEach(function (name) {
        document.addEventListener(name, onActivity, { passive: true });
    });

    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible') {
            onActivity();
        }
    });

    stayBtn && stayBtn.addEventListener('click', onStaySignedIn);
    logoutNowBtn && logoutNowBtn.addEventListener('click', submitLogout);

    scheduleIdle();
    sendTouch();
})();