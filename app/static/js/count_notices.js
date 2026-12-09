/** Закриття системних повідомлень на сторінці підрахунку. Текст зникає і з сесії. */
(function () {
    const cfgEl = document.getElementById("ccConfig");
    let cfg = {};
    try {
        cfg = cfgEl ? JSON.parse(cfgEl.textContent) : {};
    } catch (e) {
        cfg = {};
    }
    // Слухаємо документ: гібрид перемальовує блок повідомлень без перезавантаження.
    document.addEventListener("click", (e) => {
        const btn = e.target.closest("#ccNotices .cc-notice-close");
        if (!btn) return;
        const box = document.getElementById("ccNotices");
        const item = btn.closest(".cc-notice-item");
        const text = (item && item.dataset.warning) || "";
        if (item) item.remove();
        if (!box.querySelector(".cc-notice-item")) box.remove();
        if (cfg.readOnly || !cfg.carId || !text) return;
        fetch("/panel/count/" + cfg.carId + "/dismiss-warning", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                day: cfg.dayIso,
                counter_id: cfg.counterId,
                panelType: cfg.panelType,
                text: text,
            }),
        }).catch(() => {});
    });
})();
