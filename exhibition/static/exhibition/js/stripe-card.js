(() => {
    "use strict";
    let loading;
    function loadStripe() {
        if (typeof window.Stripe === "function") return Promise.resolve(window.Stripe);
        if (!loading) {
            loading = new Promise((resolve, reject) => {
                const script = document.createElement("script");
                script.src = "https://js.stripe.com/v3/";
                const failed = () => {
                    script.remove();
                    reject(new Error("Stripe.js could not be loaded"));
                };
                script.onload = () => typeof window.Stripe === "function" ? resolve(window.Stripe) : failed();
                script.onerror = failed;
                document.head.append(script);
            }).catch(error => {
                loading = undefined;
                throw error;
            });
        }
        return loading;
    }
    async function stripeInstance(node) {
        const factory = await loadStripe();
        return factory(node.dataset.key, node.dataset.account ? {stripeAccount: node.dataset.account} : {});
    }
    document.querySelectorAll(".exhibition-stripe-fields").forEach((node) => {
        const form = node.closest("form");
        const token = node.querySelector('[name="exhibition_stripe_payment_method_id"]');
        const error = node.querySelector(".exhibition-stripe-error");
        const retry = node.querySelector(".exhibition-stripe-retry");
        const buttons = [...form.querySelectorAll('button[type="submit"]')];
        const radios = [...form.querySelectorAll('input[type="radio"][name="payment"]')];
        let stripe, card, complete = false, approved = false, busy = false, initialized = false;
        const selected = () => !radios.length || radios.some(r => r.checked && r.value === "stripe");
        const update = () => buttons.forEach(b => b.disabled = busy || (selected() && !complete));
        async function initialize() {
            if (!selected() || initialized) return;
            initialized = true;
            try {
                retry.hidden = true;
                error.textContent = "";
                stripe = await stripeInstance(node);
                card = stripe.elements().create("card");
                card.mount(node.querySelector("#exhibition-stripe-card"));
                card.on("change", event => {
                    complete = event.complete;
                    token.value = "";
                    approved = false;
                    error.textContent = event.error ? event.error.message : "";
                    update();
                });
            } catch (_) {
                initialized = false;
                error.textContent = node.dataset.loadError;
                retry.hidden = false;
            }
        }
        retry.addEventListener("click", initialize);
        radios.forEach(r => r.addEventListener("change", () => { update(); initialize(); }));
        form.addEventListener("submit", async event => {
            if (!selected() || approved) return;
            event.preventDefault();
            if (!card || !complete || busy) return;
            busy = true; update();
            try {
                const result = await stripe.createPaymentMethod({type: "card", card});
                if (result.error || !result.paymentMethod || !/^pm_[A-Za-z0-9_]+$/.test(result.paymentMethod.id)) {
                    error.textContent = result.error ? result.error.message : node.dataset.cardError;
                    return;
                }
                if (!selected()) return;
                token.value = result.paymentMethod.id;
                approved = true;
                busy = false; update();
                form.requestSubmit();
            } catch (_) {
                error.textContent = node.dataset.cardError;
            } finally {
                busy = false; update();
            }
        });
        update(); initialize();
    });
    const confirmation = document.querySelector(".exhibition-stripe-confirm");
    if (confirmation) {
        const status = confirmation.querySelector(".exhibition-stripe-status");
        (async () => {
            try {
                const stripe = await stripeInstance(confirmation);
                const result = await stripe.confirmCardPayment(confirmation.dataset.secret, {return_url: confirmation.dataset.return});
                if (result.error) {
                    status.textContent = result.error.message || confirmation.dataset.loadError;
                    status.classList.add("text-danger");
                    return;
                }
                window.location.replace(confirmation.dataset.return);
            } catch (_) {
                status.textContent = confirmation.dataset.loadError;
                status.classList.add("text-danger");
            }
        })();
    }
})();
