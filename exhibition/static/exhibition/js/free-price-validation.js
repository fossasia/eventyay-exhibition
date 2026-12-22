const packagesRoot = document.querySelector('#exhibition-packages')
const packagesForm = packagesRoot?.querySelector('form')

const validatePriceInput = (input) => {
    const row = input.closest('.product-row')
    const priceCell = input.closest('.price')
    const errorEl = priceCell?.querySelector('.free-price-error')
    if (!row || !priceCell || !errorEl) {
        return true
    }

    const raw = input.value.trim()
    const minAttr = input.getAttribute('min')
    const maxAttr = input.getAttribute('max')
    const minVal = minAttr !== null && minAttr !== '' ? Number(minAttr) : null
    const maxVal = maxAttr !== null && maxAttr !== '' ? Number(maxAttr) : null
    const value = Number(raw)

    let message = ''
    if (!input.disabled) {
        if (input.validity.badInput || raw === '' || !Number.isFinite(value)) {
            message = input.dataset.invalidError || ''
        } else if (minVal !== null && Number.isFinite(minVal) && value < minVal) {
            message = input.dataset.minError || ''
        } else if (maxVal !== null && Number.isFinite(maxVal) && value > maxVal) {
            message = input.dataset.maxError || ''
        }
    }

    if (message) {
        priceCell.classList.add('has-error')
        input.setAttribute('aria-invalid', 'true')
        errorEl.textContent = message
        errorEl.hidden = false
        return false
    }

    priceCell.classList.remove('has-error')
    input.removeAttribute('aria-invalid')
    errorEl.textContent = ''
    errorEl.hidden = true
    return true
}

if (packagesForm) {
    packagesForm.noValidate = true

    const priceInputs = packagesForm.querySelectorAll('.input-product-price')
    for (const input of priceInputs) {
        if (input.disabled) {
            continue
        }
        validatePriceInput(input)
        input.addEventListener('input', () => validatePriceInput(input))
        input.addEventListener('change', () => validatePriceInput(input))
        input.addEventListener('blur', () => validatePriceInput(input))

        const checkbox = input.closest('.product-row')?.querySelector('input[type="checkbox"][name="product"], input[type="checkbox"][name="variation"]')
        checkbox?.addEventListener('change', () => validatePriceInput(input))
    }

    packagesForm.addEventListener('submit', (event) => {
        let firstInvalid = null
        const rows = packagesForm.querySelectorAll('.product-row')
        for (const row of rows) {
            const checkbox = row.querySelector('input[type="checkbox"][name="product"], input[type="checkbox"][name="variation"]')
            const input = row.querySelector('.input-product-price')
            if (!input || input.disabled || !checkbox || !checkbox.checked) {
                continue
            }
            if (!validatePriceInput(input) && !firstInvalid) {
                firstInvalid = input
            }
        }
        if (firstInvalid) {
            event.preventDefault()
            firstInvalid.scrollIntoView({ behavior: 'smooth', block: 'center' })
            firstInvalid.focus({ preventScroll: true })
        }
    })
}

if (window.location.hash === '#exhibition-packages') {
    const serverAlert = document.querySelector('.alert-danger')
    if (serverAlert) {
        window.requestAnimationFrame(() => {
            serverAlert.scrollIntoView({ behavior: 'smooth', block: 'center' })
        })
    }
}
