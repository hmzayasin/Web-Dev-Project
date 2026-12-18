const idempotencyKey = document.querySelector('[data-message-idempotency-key]');
if (idempotencyKey && window.crypto && window.crypto.getRandomValues) {
    const bytes = new Uint8Array(16);
    window.crypto.getRandomValues(bytes);
    idempotencyKey.value = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
}
