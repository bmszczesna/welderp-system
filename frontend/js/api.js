/* Shared transport and validation messages for the production-data forms. */
window.WeldERP = (() => {
    function errorMessage(detail) {
        if (Array.isArray(detail)) {
            return detail.map(error => {
                const location = (error.loc || []).filter(item => item !== 'body').join(' → ');
                return `${location ? location + ': ' : ''}${error.msg || 'Niepoprawna wartość'}`;
            }).join('\n');
        }
        return typeof detail === 'string' ? detail : 'Nie udało się wykonać operacji';
    }

    async function fetchResponse(url, options) {
        const response = await fetch(url, options);
        if (!response.ok) {
            const data = await response.json().catch(() => null);
            const error = new Error(errorMessage(data?.detail || `Błąd HTTP ${response.status}`));
            error.status = response.status;
            throw error;
        }
        return response;
    }

    async function request(url, options) {
        const response = await fetchResponse(url, options);
        const contentType = response.headers.get('content-type') || '';
        return contentType.includes('application/json') ? response.json() : null;
    }

    async function requestPdf(url) {
        const response = await fetchResponse(url);
        const pdf = await response.blob();
        if (pdf.type !== 'application/pdf') {
            throw new Error('Serwer nie zwrócił pliku PDF.');
        }
        return {pdf, usedAi: response.headers.get('X-WeldERP-Report-Mode') !== 'local'};
    }

    function downloadPdf(pdf, filename) {
        const url = URL.createObjectURL(pdf);
        const link = document.createElement('a');
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 30_000);
    }

    function json(method, data) {
        return {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)};
    }

    let metadataPromise;
    async function validatePDF(file) {
        if (!file.name.toLowerCase().endsWith('.pdf')) throw new Error('Wybierz plik PDF');
        if (!file.size) throw new Error('Plik PDF jest pusty');
        metadataPromise ||= request('/metadata/material-units').catch(error => { metadataPromise = null; throw error; });
        const metadata = await metadataPromise;
        if (file.size > metadata.max_pdf_bytes) throw new Error(`Plik PDF przekracza limit ${metadata.max_pdf_bytes / (1024 * 1024)} MB`);
        const header = new TextDecoder().decode(await file.slice(0, 5).arrayBuffer());
        if (header !== '%PDF-') throw new Error(`Plik ${file.name} nie ma nagłówka PDF`);
    }

    async function uploadPDF(partId, file) {
        await validatePDF(file);
        const data = new FormData();
        data.append('file', file);
        return request(`/parts/${partId}/upload-pdf`, {method: 'POST', body: data});
    }

    function clientKey() {
        return window.crypto?.randomUUID?.() || `part-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    }

    function localDate() {
        const date = new Date();
        return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
    }

    let userPromise;
    function getUser() {
        userPromise ||= request('/auth/me');
        return userPromise;
    }

    window.addEventListener('DOMContentLoaded', () => {
        const controls = document.querySelectorAll('[data-manager-only]');
        if (controls.length) getUser().then(user => controls.forEach(control => {
            control.hidden = user.role !== 'manager';
        })).catch(() => controls.forEach(control => { control.hidden = true; }));
    });

    return {request, requestPdf, downloadPdf, json, errorMessage, validatePDF, uploadPDF, clientKey, localDate, getUser};
})();
