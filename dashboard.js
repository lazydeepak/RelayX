// Load classic scripts in order; their top-level lexical bindings are shared.
const dashboardScripts = [
  'dashboard-state.js',
  'dashboard-nav.js',
  'dashboard-transport.js',
  'dashboard-config.js',
  'dashboard-cockpit.js',
  'dashboard-app.js',
];
for (const source of dashboardScripts) {
  await new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = '/' + source;
    script.onload = resolve;
    script.onerror = () => reject(new Error('Failed to load ' + source));
    document.head.append(script);
  });
}
