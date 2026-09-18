[Environment]::SetEnvironmentVariable("CLAUDE_CODE_OAUTH_TOKEN", $null, "User")
[Environment]::SetEnvironmentVariable("CLAUDE_CODE_OAUTH_TOKEN", (Read-Host "Paste token"), "User")
$env:CLAUDE_CODE_OAUTH_TOKEN = "sk-ant-oat01-..."
