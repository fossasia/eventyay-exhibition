(function () {
    function positionMenu(menu, trigger) {
        const anchor = trigger.getBoundingClientRect()
        const gap = 6
        const padding = 8
        const width = menu.offsetWidth
        const height = menu.offsetHeight
        const left = Math.max(padding, Math.min(anchor.right - width, window.innerWidth - width - padding))
        const below = anchor.bottom + gap
        const above = anchor.top - height - gap
        const top = below + height <= window.innerHeight - padding || above < padding ? below : above
        menu.style.left = `${left}px`
        menu.style.top = `${Math.max(padding, Math.min(top, window.innerHeight - height - padding))}px`
    }

    function init() {
        if (!('showPopover' in HTMLElement.prototype)) return
        document.querySelectorAll('.exhibition-row-menu-trigger').forEach(function (trigger) {
            const menu = document.getElementById(trigger.getAttribute('popovertarget'))
            if (!menu || menu.dataset.positionBound) return
            menu.dataset.positionBound = 'true'
            menu.addEventListener('toggle', function (event) {
                const open = event.newState === 'open'
                trigger.setAttribute('aria-expanded', String(open))
                if (open) positionMenu(menu, trigger)
            })
        })
    }

    function reposition() {
        document.querySelectorAll('.exhibition-row-actions-list:popover-open').forEach(function (menu) {
            const trigger = document.querySelector(`[popovertarget="${menu.id}"]`)
            if (!trigger) return
            const anchor = trigger.getBoundingClientRect()
            if (anchor.bottom < 0 || anchor.top > window.innerHeight || anchor.right < 0 || anchor.left > window.innerWidth) {
                menu.hidePopover()
            } else {
                positionMenu(menu, trigger)
            }
        })
    }

    document.addEventListener('DOMContentLoaded', init)
    document.addEventListener('eventyay:ajax-results-replaced', init)
    if ('showPopover' in HTMLElement.prototype) {
        window.addEventListener('resize', reposition)
        window.addEventListener('scroll', reposition, true)
    }
})()
