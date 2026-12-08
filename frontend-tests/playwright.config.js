const path = require('node:path');
const {defineConfig, devices} = require('@playwright/test');

const externalBaseUrl = process.env.WELDERP_BASE_URL;
const testPort = 8019;
const testBaseUrl = `http://127.0.0.1:${testPort}`;
const python = process.env.PYTHON || (process.platform === 'win32'
    ? path.resolve(__dirname, '../.venv/Scripts/python.exe')
    : 'python');

module.exports = defineConfig({
    testDir: './tests',
    fullyParallel: true,
    forbidOnly: Boolean(process.env.CI),
    retries: process.env.CI ? 1 : 0,
    reporter: process.env.CI ? 'line' : 'list',
    use: {
        baseURL: externalBaseUrl || testBaseUrl,
        trace: 'retain-on-failure',
        ...devices['Desktop Chrome'],
    },
    ...(!externalBaseUrl ? {
        webServer: {
            command: `"${python}" -m scripts.test_ui_server ${testPort}`,
            cwd: path.resolve(__dirname, '..'),
            url: `${testBaseUrl}/health`,
            reuseExistingServer: false,
            gracefulShutdown: {signal: 'SIGTERM', timeout: 5000},
            timeout: 120_000,
        },
    } : {}),
});
