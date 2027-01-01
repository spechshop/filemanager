// Keep the entry point identifiable across config changes while ps displays the label.
// Node opens fds close-on-exec, so terminal commands do not inherit this identity.
const fs = require('node:fs');
const path = require('node:path');
const entry = fs.realpathSync(process.argv[1]);
fs.openSync(entry, 'r');
fs.writeFileSync('/proc/self/comm', path.basename(entry));
