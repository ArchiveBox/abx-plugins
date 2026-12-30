export const ArchiveBoxBrowser = async () => ({
  "shell.env": async ({ sessionID }, { env }) => {
    if (sessionID) env.ARCHIVEBOX_OPENCODE_SESSION_ID = sessionID;
  },
});
