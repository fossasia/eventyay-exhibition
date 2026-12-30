(function () {
    const animations = new WeakMap()
    const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)')

    function reset(panel) {
        panel.classList.remove('exhibition-filter-closing')
        panel.style.removeProperty('overflow')
        panel.inert = false
    }

    // The shared core listener remains responsible for hidden and aria-expanded.
    // Capture only geometry before it runs, then animate the resulting state.
    document.addEventListener('click', function (event) {
        const toggle = event.target.closest('.exhibition-admin [data-advanced-filter-toggle]')
        if (!toggle || reducedMotion.matches || !Element.prototype.animate) return
        const root = toggle.closest('[data-advanced-filter-search]')
        const panel = root && root.querySelector('[data-advanced-filter-advanced]')
        if (!panel) return
        const initialHeight = panel.getBoundingClientRect().height
        const isCollapsed = panel.hidden
        const previous = animations.get(panel)
        if (previous) {
            previous.cancel()
            animations.delete(panel)
        }
        reset(panel)

        requestAnimationFrame(function () {
            if (!panel.isConnected || panel.hidden === isCollapsed) return
            const closing = panel.hidden
            if (closing) {
                panel.classList.add('exhibition-filter-closing')
                panel.inert = true
            }
            const style = getComputedStyle(panel)
            const height = panel.getBoundingClientRect().height
            const expanded = {
                height: `${height}px`, opacity: 1,
                paddingTop: style.paddingTop, paddingBottom: style.paddingBottom,
                borderTopWidth: style.borderTopWidth, borderBottomWidth: style.borderBottomWidth,
            }
            const collapsed = {
                height: '0px', opacity: 0, paddingTop: '0px', paddingBottom: '0px',
                borderTopWidth: '0px', borderBottomWidth: '0px',
            }
            const from = initialHeight > 0 ? { ...expanded, height: `${initialHeight}px` } : collapsed
            const to = closing ? collapsed : expanded
            panel.style.overflow = 'hidden'
            const animation = panel.animate([from, to], { duration: 180, easing: 'cubic-bezier(.2,.75,.25,1)', fill: 'both' })
            animations.set(panel, animation)
            animation.finished.then(function () {
                if (animations.get(panel) !== animation) return
                animations.delete(panel)
                animation.cancel()
                reset(panel)
            }).catch(function () {
                // A quick second click can cancel the previous animation.
                if (animations.get(panel) === animation) {
                    animations.delete(panel)
                    reset(panel)
                }
            })
        })
    }, true)
})()
