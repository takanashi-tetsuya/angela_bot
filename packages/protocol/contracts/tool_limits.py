"""Byte limits shared by the workspace and its JSON transports."""

WORKSPACE_FILE_BYTES = 64 * 1024
# A UTF-8 control character can expand to six bytes in JSON. Leave room for
# the envelope and full-content approval preview at the workspace size limit.
TOOL_FRAME_BYTES = 512 * 1024

COMMAND_ARGUMENT_COUNT = 64
COMMAND_ARGUMENT_BYTES = 8196
COMMAND_JSON_BYTES = 64 * 1024
