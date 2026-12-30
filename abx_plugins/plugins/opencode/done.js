// Native OpenCode custom tool, installed only in a bounded task's config directory.
import { tool } from "@opencode-ai/plugin";

export default tool({
  description:
    "Finish the current task after completing the requested work, or after explaining why you are stuck. Leave the browser and tabs open.",
  args: {
    status: tool.schema.enum(["succeeded", "failed"]).describe(
      "Use succeeded when the work is complete and failed if you are stuck."
    ),
  },
  async execute({ status }) {
    return status;
  },
});
