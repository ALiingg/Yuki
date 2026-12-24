use std::path::PathBuf;
use std::time::Duration;

use anyhow::{Context, Result, anyhow};
use futures_util::StreamExt;
use reqwest::Client;
use serde::Deserialize;
use sha2::{Digest, Sha256};
use tokio::io::AsyncWriteExt;

pub const CURRENT_VERSION: &str = env!("CARGO_PKG_VERSION");
pub const REPO_URL: &str = "https://github.com/ALiingg/Yuki/releases";
const LATEST_API: &str = "https://api.github.com/repos/ALiingg/Yuki/releases/latest";

#[derive(Clone, Debug)]
pub struct UpdateInfo {
    pub version: String,
    pub tag_name: String,
    pub asset_name: String,
    pub download_url: String,
    pub release_notes: String,
    pub size_bytes: u64,
    pub expected_sha256: Option<String>,
}

#[derive(Clone, Debug)]
pub enum UpdateStatus {
    Idle,
    Checking,
    UpToDate,
    Available(UpdateInfo),
    Downloading { info: UpdateInfo, progress: u8 },
    Installing(String),
    Error(String),
}

#[derive(Deserialize)]
struct GhRelease {
    tag_name: String,
    #[serde(default)]
    body: String,
    #[serde(default)]
    assets: Vec<GhAsset>,
}

#[derive(Deserialize)]
struct GhAsset {
    name: String,
    browser_download_url: String,
    #[serde(default)]
    size: u64,
    #[serde(default)]
    digest: Option<String>,
}

fn parse_semver(raw: &str) -> Vec<u32> {
    let cleaned = raw
        .trim()
        .trim_start_matches('v')
        .trim_start_matches('V')
        .split('-')
        .next()
        .unwrap_or("");
    cleaned
        .split('.')
        .filter_map(|p| p.parse::<u32>().ok())
        .collect()
}

pub fn is_newer_version(remote: &str, current: &str) -> bool {
    let r = parse_semver(remote);
    let c = parse_semver(current);
    let len = r.len().max(c.len());
    for i in 0..len {
        let rv = *r.get(i).unwrap_or(&0);
        let cv = *c.get(i).unwrap_or(&0);
        if rv != cv {
            return rv > cv;
        }
    }
    false
}

pub async fn check_latest_release() -> Result<Option<UpdateInfo>> {
    let client = Client::builder()
        .connect_timeout(Duration::from_secs(12))
        .timeout(Duration::from_secs(30))
        .build()?;

    let resp = client
        .get(LATEST_API)
        .header("Accept", "application/vnd.github+json")
        .header("User-Agent", format!("Yuki-Desktop/{CURRENT_VERSION}"))
        .send()
        .await
        .context("无法连接 GitHub Releases")?;

    if resp.status().as_u16() == 404 {
        return Ok(None);
    }
    if !resp.status().is_success() {
        return Err(anyhow!("GitHub API HTTP {}", resp.status()));
    }

    let rel: GhRelease = resp.json().await?;
    let version = rel
        .tag_name
        .trim()
        .trim_start_matches('v')
        .trim_start_matches('V')
        .to_string();

    if !is_newer_version(&version, CURRENT_VERSION) {
        return Ok(None);
    }

    let asset = rel
        .assets
        .iter()
        .find(|a| {
            let low = a.name.to_ascii_lowercase();
            low.ends_with(".exe") && low.contains("setup")
        })
        .or_else(|| {
            rel.assets
                .iter()
                .find(|a| a.name.to_ascii_lowercase().ends_with(".exe"))
        });

    let Some(asset) = asset else {
        return Ok(None);
    };

    let expected_sha256 = asset
        .digest
        .as_deref()
        .and_then(|d| d.strip_prefix("sha256:"))
        .filter(|h| h.len() == 64)
        .map(|s| s.to_string());

    Ok(Some(UpdateInfo {
        version,
        tag_name: rel.tag_name,
        asset_name: asset.name.clone(),
        download_url: asset.browser_download_url.clone(),
        release_notes: rel.body,
        size_bytes: asset.size,
        expected_sha256,
    }))
}

pub async fn download_installer(
    info: &UpdateInfo,
    progress_tx: async_channel::Sender<u8>,
) -> Result<PathBuf> {
    let client = Client::builder()
        .connect_timeout(Duration::from_secs(15))
        .timeout(Duration::from_secs(600))
        .build()?;

    let resp = client
        .get(&info.download_url)
        .header("User-Agent", format!("Yuki-Desktop/{CURRENT_VERSION}"))
        .send()
        .await
        .context("下载 Windows 安装包失败")?
        .error_for_status()?;

    let total = resp.content_length().unwrap_or(info.size_bytes);
    let update_dir = std::env::temp_dir().join("yuki-update");
    tokio::fs::create_dir_all(&update_dir).await?;
    let file_path = update_dir.join(&info.asset_name);
    let part_path = update_dir.join(format!("{}.part", info.asset_name));
    let mut file = tokio::fs::File::create(&part_path).await?;

    let mut hasher = Sha256::new();
    let mut downloaded: u64 = 0;
    let mut last_pct: u8 = 0;
    let mut stream = resp.bytes_stream();

    while let Some(chunk) = stream.next().await {
        let bytes = chunk?;
        file.write_all(&bytes).await?;
        hasher.update(&bytes);
        downloaded += bytes.len() as u64;
        if total > 0 {
            let pct = ((downloaded.saturating_mul(100)) / total).min(100) as u8;
            if pct != last_pct {
                last_pct = pct;
                let _ = progress_tx.try_send(pct);
            }
        }
    }
    file.flush().await?;
    drop(file);

    if let Some(expected) = &info.expected_sha256 {
        let actual = format!("{:x}", hasher.finalize());
        if !actual.eq_ignore_ascii_case(expected) {
            let _ = tokio::fs::remove_file(&part_path).await;
            return Err(anyhow!("安装包 SHA-256 校验失败，已中止更新"));
        }
    }
    let _ = tokio::fs::remove_file(&file_path).await;
    tokio::fs::rename(&part_path, &file_path).await?;
    let _ = progress_tx.try_send(100);
    Ok(file_path)
}

pub fn launch_silent_installer(installer_path: &PathBuf) -> Result<()> {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const DETACHED_PROCESS: u32 = 0x00000008;
        std::process::Command::new(installer_path)
            .args(["/S", "/RELAUNCH"])
            .creation_flags(DETACHED_PROCESS)
            .spawn()
            .context("无法启动自动更新安装程序")?;
    }
    Ok(())
}
