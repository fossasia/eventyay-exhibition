(function () {
    function init() {
        document.querySelectorAll('[data-addon-stepper]').forEach(function (stepper) {
            const input = stepper.querySelector('input[type="number"]')
            const decrease = stepper.querySelector('[data-addon-step="-1"]')
            const increase = stepper.querySelector('[data-addon-step="1"]')
            if (!input || !decrease || !increase || stepper.hasAttribute('data-stepper-ready')) return

            function sync() {
                const value = input.valueAsNumber
                const min = Number(input.min || 0)
                const max = input.max === '' ? Infinity : Number(input.max)
                decrease.disabled = input.disabled || !Number.isFinite(value) || value <= min
                increase.disabled = input.disabled || (Number.isFinite(value) && value >= max)
            }

            function step(direction) {
                if (input.disabled) return
                if (direction > 0) input.stepUp()
                else input.stepDown()
                input.dispatchEvent(new Event('input', { bubbles: true }))
                input.dispatchEvent(new Event('change', { bubbles: true }))
                sync()
            }

            decrease.addEventListener('click', function () { step(-1) })
            increase.addEventListener('click', function () { step(1) })
            input.addEventListener('input', sync)
            input.addEventListener('change', sync)
            if (input.form) input.form.addEventListener('reset', function () { requestAnimationFrame(sync) })
            stepper.setAttribute('data-stepper-ready', '')
            decrease.hidden = false
            increase.hidden = false
            sync()
        })
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init)
    else init()
})()
