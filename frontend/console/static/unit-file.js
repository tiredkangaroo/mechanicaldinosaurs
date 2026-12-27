// Reads the text of systemd unit files, and knows the usual settings in them.
const UnitFile = (() => {
  // --- reading ---

  // Every setting, with the lines it's on: a line that ends in \ goes on in the next one.
  function parse(text) {
    const lines = text.split("\n");
    const entries = [];
    const sections = []; // { name, start, end }; end is after its last line
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line || line[0] === "#" || line[0] === ";") continue;
      const header = /^\[(.*)\]$/.exec(line);
      if (header) {
        if (sections.length) sections.at(-1).end = i;
        sections.push({ name: header[1], start: i, end: lines.length });
        continue;
      }
      const start = i;
      let content = lines[i];
      while (/\\\s*$/.test(content) && i + 1 < lines.length) {
        content = content.replace(/\s*\\\s*$/, " ");
        i += 1;
        if (!/^\s*[#;]/.test(lines[i])) content += lines[i].trim();
        else content += "\\"; // comments in between don't end it
      }
      const equals = content.indexOf("=");
      if (equals < 0) continue;
      entries.push({
        section: sections.at(-1)?.name || "",
        key: content.slice(0, equals).trim(),
        value: content.slice(equals + 1).trim(),
        start,
        end: i + 1,
      });
    }
    return { lines, entries, sections };
  }

  const find = (text, section, key) =>
    parse(text).entries.filter((entry) => entry.section === section && entry.key === key);

  // --- colours: [{ kind, text }] for a line, "" for plain text ---

  function tokens(line, continues) {
    if (/^\s*[#;]/.test(line)) return [{ kind: "comment", text: line }];
    if (!continues && /^\s*\[.*\]\s*$/.test(line)) return [{ kind: "section", text: line }];
    const equals = continues ? -1 : line.indexOf("=");
    if (!continues && equals < 0) return [{ kind: "", text: line }];
    const result = [];
    if (!continues) result.push({ kind: "key", text: line.slice(0, equals) }, { kind: "equals", text: "=" });
    const value = line.slice(equals + 1);
    let last = 0;
    // %h and the like, $VARIABLES, and the \ at the end
    for (const match of value.matchAll(/%[%A-Za-z]|\$\{\w+\}|\$\w+|\\\s*$/g)) {
      result.push({ kind: "value", text: value.slice(last, match.index) }, { kind: "special", text: match[0] });
      last = match.index + match[0].length;
    }
    result.push({ kind: "value", text: value.slice(last) });
    return result.filter((token) => token.text);
  }

  function highlight(text) {
    let continues = false;
    return text.split("\n").map((line) => {
      const result = tokens(line, continues);
      if (!/^\s*[#;]/.test(line)) continues = /\\\s*$/.test(line);
      return result;
    });
  }

  // --- the usual settings: [name, what it does, values to suggest] ---

  const YES_NO = ["yes", "no"];
  const TARGETS = ["network.target", "network-online.target", "multi-user.target", "graphical.target", "local-fs.target", "remote-fs.target", "time-sync.target"];
  const OUTPUTS = ["journal", "null", "inherit", "append:/var/log/", "file:/var/log/"];
  const SETTINGS = {
    Unit: [
      ["Description", "What the service is, in a few words"],
      ["Documentation", "Links to its documentation"],
      ["After", "Start after these units", TARGETS],
      ["Before", "Start before these units", TARGETS],
      ["Wants", "Start these units too, if possible", TARGETS],
      ["Requires", "Start these units too, and stop if they stop", TARGETS],
      ["BindsTo", "Like Requires, but also stops if they disappear"],
      ["PartOf", "Stop and restart together with these units"],
      ["Conflicts", "Never run at the same time as these units"],
      ["OnFailure", "Units to start if this one fails"],
      ["ConditionPathExists", "Only start if this path exists"],
      ["RequiresMountsFor", "Wait until these paths are mounted"],
      ["StartLimitIntervalSec", "The time in which starts are counted"],
      ["StartLimitBurst", "How many starts are allowed in that time"],
    ],
    Service: [
      ["Type", "How systemd knows that it has started", ["simple", "exec", "notify", "forking", "oneshot", "dbus", "idle"]],
      ["ExecStart", "The command to run, with the full path of the program"],
      ["ExecStartPre", "A command to run before it"],
      ["ExecStartPost", "A command to run once it has started"],
      ["ExecReload", "How to have it read its settings again", ["/bin/kill -HUP $MAINPID"]],
      ["ExecStop", "How to stop it, if not with a signal"],
      ["ExecStopPost", "A command to run after it stopped"],
      ["WorkingDirectory", "The folder to run it in"],
      ["User", "The user to run it as (root by default)"],
      ["Group", "The group to run it as"],
      ["SupplementaryGroups", "Other groups it's in"],
      ["DynamicUser", "Run it as a user made just for it", YES_NO],
      ["Environment", "An environment variable, as NAME=value"],
      ["EnvironmentFile", "A file with environment variables; - in front if it may be missing"],
      ["Restart", "When to start it again after it exits", ["always", "on-failure", "on-abnormal", "on-success", "on-abort", "on-watchdog", "no"]],
      ["RestartSec", "How long to wait before that, e.g. 5s"],
      ["RemainAfterExit", "Count as running after the command is done", YES_NO],
      ["PIDFile", "Where a forking service writes its process ID"],
      ["TimeoutStartSec", "How long it may take to start"],
      ["TimeoutStopSec", "How long it may take to stop before it's killed"],
      ["RuntimeMaxSec", "Stop it after this long"],
      ["WatchdogSec", "Restart it if it doesn't report for this long"],
      ["KillMode", "Which processes to stop", ["control-group", "mixed", "process", "none"]],
      ["KillSignal", "The signal to stop it with", ["SIGTERM", "SIGINT", "SIGQUIT"]],
      ["SuccessExitStatus", "Other exit codes that aren't failures"],
      ["StandardInput", "Where its input comes from", ["null", "tty", "socket"]],
      ["StandardOutput", "Where its output goes (the logs by default)", OUTPUTS],
      ["StandardError", "Where its errors go", OUTPUTS],
      ["SyslogIdentifier", "Its name in the logs"],
      ["MemoryMax", "The most memory it may use, e.g. 512M"],
      ["MemoryHigh", "Slow it down above this much memory"],
      ["CPUQuota", "The most CPU time, e.g. 50% of one core"],
      ["CPUWeight", "Its share of the CPU, from 1 to 10000 (100 by default)"],
      ["TasksMax", "The most processes and threads"],
      ["LimitNOFILE", "The most open files"],
      ["Nice", "Its priority, from -20 (first) to 19 (last)"],
      ["OOMScoreAdjust", "How soon to kill it when memory runs out"],
      ["UMask", "Permissions that new files don't get"],
      ["RuntimeDirectory", "A folder to make for it in /run"],
      ["StateDirectory", "A folder to make for it in /var/lib"],
      ["CacheDirectory", "A folder to make for it in /var/cache"],
      ["LogsDirectory", "A folder to make for it in /var/log"],
      ["AmbientCapabilities", "Privileges to give it", ["CAP_NET_BIND_SERVICE", "CAP_NET_ADMIN", "CAP_NET_RAW"]],
      ["CapabilityBoundingSet", "The only privileges it can ever have", ["CAP_NET_BIND_SERVICE", "CAP_NET_ADMIN", "CAP_NET_RAW"]],
      ["NoNewPrivileges", "Never let it gain privileges", YES_NO],
      ["ProtectSystem", "Make system folders read-only", ["strict", "full", "true", "false"]],
      ["ProtectHome", "Hide home folders", ["true", "read-only", "tmpfs", "false"]],
      ["PrivateTmp", "Give it its own /tmp", YES_NO],
      ["PrivateDevices", "Hide the machine's devices", YES_NO],
      ["ReadWritePaths", "Paths it can write to despite ProtectSystem"],
      ["ReadOnlyPaths", "Paths it can't write to"],
      ["Delegate", "Let it manage its own control groups", YES_NO],
    ],
    Install: [
      ["WantedBy", "Start it together with this, once it's set to start at boot", ["multi-user.target", "graphical.target", "default.target"]],
      ["RequiredBy", "Like WantedBy, but that fails if this one does", ["multi-user.target"]],
      ["Alias", "Other names for the service"],
      ["Also", "Units to turn on and off together with it"],
    ],
  };

  return { parse, find, highlight, SETTINGS };
})();
