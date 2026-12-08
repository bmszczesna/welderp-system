const {randomUUID} = require('node:crypto');
const {test, expect} = require('@playwright/test');

test('Kanban refreshes in a second window after a real API save', async ({page, context}) => {
    test.skip(Boolean(process.env.WELDERP_BASE_URL), 'Wymaga tymczasowej bazy uruchamianej przez Playwright.');

    const key = randomUUID();
    const account = {username: `kanban-${key}`, password: key};
    const registration = await context.request.post('/register/', {
        data: {...account, full_name: 'Test dwóch okien'},
    });
    expect(registration.status()).toBe(201);
    expect((await context.request.post('/login/', {data: account})).ok()).toBeTruthy();

    const secondWindow = await context.newPage();
    await secondWindow.clock.install();
    await page.goto('/kanban.html');
    const initialOrders = secondWindow.waitForResponse(response =>
        new URL(response.url()).pathname === '/orders/' && response.ok()
    );
    await secondWindow.goto('/kanban.html');
    await initialOrders;

    const orderNumber = `KANBAN-${key}`;
    const secondCard = secondWindow.locator('.order-card').filter({hasText: orderNumber});
    await expect(secondCard).toHaveCount(0);

    const received = new Date();
    const deadline = new Date(received.getTime() + 7 * 24 * 60 * 60 * 1000);
    const created = await context.request.post('/orders/', {data: {
        order_number: orderNumber,
        client_name: 'Test integracji',
        date_received: received.toISOString(),
        date_deadline: deadline.toISOString(),
        parts: [{part_name: 'Rama', steps: [{step_name: 'Cięcie'}]}],
    }});
    expect(created.status()).toBe(201);

    await page.getByRole('button', {name: 'Odśwież'}).click();
    await expect(page.locator('.order-card').filter({hasText: orderNumber})).toBeVisible();
    await secondWindow.bringToFront();
    await secondWindow.clock.fastForward(30_000);
    await expect(secondCard).toBeVisible();
});
