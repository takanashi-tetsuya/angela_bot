//! Operator-installed adapter for exactly six host status probes.
//! Uses the pinned upstream Codex Linux helper and typed permission profile.
//! No command, path, or argument is accepted from a conversation or model.
use codex_protocol::models::PermissionProfile;
use codex_protocol::protocol::{
    FileSystemAccessMode, FileSystemPath, FileSystemSandboxEntry, FileSystemSandboxPolicy,
    FileSystemSpecialPath, NetworkSandboxPolicy,
};
use codex_utils_absolute_path::AbsolutePathBuf;
use std::os::unix::process::CommandExt;
use std::process::Command;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = std::env::args().skip(1);
    let operation = args.next().ok_or("Expected a registered diagnostic")?;
    if args.next().is_some() {
        return Err("Unexpected diagnostic arguments".into());
    }
    let command: &[&str] = match operation.as_str() {
        "system_name" => &["/usr/bin/uname", "-s"],
        "utc_time" => &["/usr/bin/date", "-u", "+%Y-%m-%dT%H:%M:%SZ"],
        "cpu_load" => &["/usr/bin/cat", "/proc/loadavg"],
        "memory_usage" => &["/usr/bin/free", "-m"],
        "disk_usage" => &["/usr/bin/df", "-h", "/"],
        "gpu_usage" => &["/usr/bin/nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu", "--format=csv"],
        _ => return Err("Unregistered diagnostic".into()),
    };
    let workdir = std::env::current_dir()?.canonicalize()?;
    let binary = std::env::current_exe()?.canonicalize()?;
    let helper = binary.parent().ok_or("Missing helper directory")?
        .join("codex-linux-sandbox").canonicalize()?;
    let entries = vec![
        FileSystemSandboxEntry {
            path: FileSystemPath::Special { value: FileSystemSpecialPath::Minimal },
            access: FileSystemAccessMode::Read,
            missing_path_behavior: None,
        },
        FileSystemSandboxEntry {
            path: AbsolutePathBuf::from_absolute_path(&workdir)?.into(),
            access: FileSystemAccessMode::Read,
            missing_path_behavior: None,
        },
        FileSystemSandboxEntry {
            path: AbsolutePathBuf::from_absolute_path(&helper)?.into(),
            access: FileSystemAccessMode::Read,
            missing_path_behavior: None,
        },
    ];
    let profile = PermissionProfile::from_runtime_permissions(
        &FileSystemSandboxPolicy::restricted(entries), NetworkSandboxPolicy::Restricted,
    );
    let encoded = serde_json::to_string(&profile)?;
    let failure = Command::new(helper)
        .arg("--sandbox-policy-cwd").arg(&workdir)
        .arg("--permission-profile").arg(encoded)
        .arg("--").args(command)
        .env_clear().env("HOME", &workdir).env("CODEX_HOME", &workdir)
        .env("LC_ALL", "C").env("PATH", "/usr/bin:/bin")
        .current_dir(workdir).exec();
    Err(failure.into())
}
