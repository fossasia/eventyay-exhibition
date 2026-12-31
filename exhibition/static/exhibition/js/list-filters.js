(function () {
    function syncFilterCount() {
        var region = document.querySelector('[data-ajax-results-region]')
        if (!region) {
            return
        }
        var badge = document.querySelector('[data-filter-count-badge]')
        if (badge) {
            var count = parseInt(region.dataset.filterCount, 10) || 0
            badge.textContent = count ? String(count) : ''
            badge.hidden = count === 0
        }
        var orderingInput = document.querySelector('.advanced-filter-search-form input[name="ordering"]')
        if (orderingInput && typeof region.dataset.currentOrdering === 'string') {
            orderingInput.value = region.dataset.currentOrdering
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', syncFilterCount)
    } else {
        syncFilterCount()
    }
    document.addEventListener('eventyay:ajax-results-replaced', syncFilterCount)
})()
