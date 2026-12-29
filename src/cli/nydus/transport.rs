//! Stream one authenticated closure into a Nydus OCI tar input. No source
//! files or temporary tarball are written on the host filesystem.
use std::io;

use ring::digest::{Context, SHA256};
use tokio::io::{AsyncWrite, AsyncWriteExt};

use super::{check, Result};
use crate::snapshot::{
    OwnedChunkedFile, SnapshotFile, SnapshotReader, ValidatedSnapshotClosure, OBJECT_CAP,
};

const BLOCK: usize = 512;
const ZERO: [u8; BLOCK] = [0; BLOCK];
const MAX_BATCH: usize = 128;
const MAX_BODY: u64 = 7 * 1024 * 1024;

pub(super) fn path_ok(path: &str) -> bool {
    !path.contains('\0')
        && path
            .split('/')
            .all(|s| !matches!(s, "" | "." | ".." | ".git") && !s.starts_with(".wh."))
}

fn link_ok(name: &str, link: &str) -> bool {
    if link.is_empty() || link.len() > 4095 || link.starts_with('/') || link.contains('\0') {
        return false;
    }
    // A component can itself be a symlink. Only the initial parent
    // traversals are safe to evaluate lexically against a verified directory.
    let mut depth = name.matches('/').count();
    let mut entered = false;
    for component in link.split('/') {
        match component {
            "" | "." => (),
            ".." if entered || depth == 0 => return false,
            ".." => depth -= 1,
            ".git" => return false,
            s if s.starts_with(".wh.") => return false,
            _ => entered = true,
        }
    }
    true
}

fn octal(field: &mut [u8], mut n: u64) -> Result<()> {
    let (last, digits) = field.split_last_mut().ok_or("empty tar number")?;
    *last = 0;
    for x in digits.iter_mut().rev() {
        *x = b'0' + (n & 7) as u8;
        n >>= 3;
    }
    check(n == 0, "tar field overflow")
}

fn header(
    name: &str,
    link: &str,
    kind: u8,
    mode: u64,
    size: u64,
    owner: (u32, u32),
) -> Result<[u8; BLOCK]> {
    check(name.len() <= 100 && link.len() <= 100, "unencoded tar name")?;
    let mut h = ZERO;
    h[..name.len()].copy_from_slice(name.as_bytes());
    octal(&mut h[100..108], mode)?;
    octal(&mut h[108..116], owner.0.into())?;
    octal(&mut h[116..124], owner.1.into())?;
    octal(&mut h[124..136], size)?;
    // A fixed time keeps the representation independent of the export run.
    octal(&mut h[136..148], 1)?;
    h[148..156].fill(b' ');
    h[156] = kind;
    h[157..157 + link.len()].copy_from_slice(link.as_bytes());
    h[257..265].copy_from_slice(b"ustar\x0000");
    let sum = h.iter().map(|&n| u64::from(n)).sum();
    octal(&mut h[148..155], sum)?;
    Ok(h)
}

fn pax(key: &str, value: &str) -> String {
    let field = format!(" {key}={value}\n");
    let mut n = field.len() + 1;
    loop {
        let line = format!("{n}{field}");
        if n == line.len() {
            return line;
        }
        n = line.len();
    }
}

async fn pad(w: &mut (impl AsyncWrite + Unpin), size: u64) -> io::Result<()> {
    let n = (BLOCK - size as usize % BLOCK) % BLOCK;
    w.write_all(&ZERO[..n]).await
}

async fn entry(
    w: &mut (impl AsyncWrite + Unpin),
    name: &str,
    link: &str,
    kind: u8,
    mode: u64,
    size: u64,
    owner: (u32, u32),
) -> Result<()> {
    let mut extra = String::new();
    let name = if name.len() > 100 {
        extra.push_str(&pax("path", name));
        "PaxEntry"
    } else {
        name
    };
    let link = if link.len() > 100 {
        extra.push_str(&pax("linkpath", link));
        ""
    } else {
        link
    };
    if !extra.is_empty() {
        let len = extra.len() as u64;
        w.write_all(&header("PaxHeader", "", b'x', 0o600, len, owner)?)
            .await?;
        w.write_all(extra.as_bytes()).await?;
        pad(w, len).await?;
    }
    w.write_all(&header(name, link, kind, mode, size, owner)?)
        .await?;
    Ok(())
}

async fn begin_file(
    w: &mut (impl AsyncWrite + Unpin),
    f: &SnapshotFile,
    bytes: Option<&[u8]>,
    owner: (u32, u32),
) -> Result<()> {
    let name = &f.rel_path;
    check(path_ok(name), "unsafe snapshot path or OCI whiteout")?;
    if f.fs_kind == "symlink" {
        let target = std::str::from_utf8(bytes.ok_or("missing symlink bytes")?)?;
        check(link_ok(name, target), "unsupported snapshot symlink")?;
        entry(w, name, target, b'2', 0o777, 0, owner).await?;
        return Ok(());
    }
    let mode = match f.fs_kind.as_str() {
        "regular" => 0o644,
        "executable" => 0o755,
        _ => return Err("unsupported snapshot entry".into()),
    };
    entry(w, name, "", b'0', mode, f.size, owner).await?;
    if let Some(body) = bytes {
        check(f.size == body.len() as u64, "wrong content size")?;
        w.write_all(body).await?;
        pad(w, f.size).await?;
    }
    Ok(())
}

fn small_count(files: &[SnapshotFile]) -> usize {
    let mut total = 0;
    files
        .iter()
        .take(MAX_BATCH)
        .take_while(|file| {
            if file.size > OBJECT_CAP || file.size > MAX_BODY - total {
                return false;
            }
            total += file.size;
            true
        })
        .count()
}

async fn large(
    w: &mut (impl AsyncWrite + Unpin),
    reader: &SnapshotReader,
    file: &SnapshotFile,
    owner: (u32, u32),
) -> Result<()> {
    begin_file(w, file, None, owner).await?;
    let source =
        OwnedChunkedFile::open(reader, &file.rel_path, &file.content_digest, file.size).await?;
    let mut digest = Context::new(&SHA256);
    let mut at = 0;
    while at < file.size {
        let n = (file.size - at).min(4 * 1024 * 1024);
        let range = source.read_range_owned(at, n).await?;
        check(range.len() as u64 == n, "incomplete file range")?;
        digest.update(range.as_bytes());
        w.write_all(range.as_bytes()).await?;
        at += n;
    }
    check(
        file.content_digest == format!("sha256:{}", hex::encode(digest.finish().as_ref())),
        "inconsistent whole-file digest",
    )?;
    pad(w, file.size).await?;
    Ok(())
}

pub(super) async fn send(
    w: &mut (impl AsyncWrite + Unpin),
    reader: &SnapshotReader,
    closure: &ValidatedSnapshotClosure,
    owner: (u32, u32),
) -> Result<()> {
    reader.seed_content_membership(closure)?;
    entry(w, ".", "", b'5', 0o755, 0, owner).await?;
    let mut dirs = closure
        .directories()
        .iter()
        .filter(|d| !d.rel_path.is_empty())
        .collect::<Vec<_>>();
    dirs.sort_unstable_by(|a, b| a.rel_path.cmp(&b.rel_path));
    for dir in dirs {
        check(path_ok(&dir.rel_path), "unsafe snapshot directory")?;
        entry(w, &dir.rel_path, "", b'5', 0o755, 0, owner).await?;
    }
    let caps = &reader.capabilities().features;
    let mut files = closure.files();
    while let Some(first) = files.first() {
        let n = if caps.objects { small_count(files) } else { 0 };
        if n != 0 {
            let batch = reader.read_content_batch(&files[..n]).await?;
            for file in &files[..n] {
                let body = batch
                    .get(&file.content_digest)
                    .ok_or("missing batch member")?;
                begin_file(w, file, Some(body.as_bytes()), owner).await?;
            }
            files = &files[n..];
        } else {
            if first.size > OBJECT_CAP && caps.chunk_reads {
                large(w, reader, first, owner).await?;
            } else {
                // The existing reader enforces its own cap for a raw fallback.
                let body = reader.read_content(first, false).await?;
                begin_file(w, first, Some(body.as_bytes()), owner).await?;
            }
            files = &files[1..];
        }
    }
    reader.ensure_lease().await?;
    w.write_all(&[0; BLOCK * 2]).await?;
    w.shutdown().await?;
    Ok(())
}

#[cfg(test)]
mod test {
    use super::*;

    #[test]
    fn checked_paths_reject_oci_deletions_and_escaping_links() {
        for s in [
            "/absolute",
            "a/../b",
            "a//b",
            "a/./b",
            "a/.wh.b",
            "a/.wh..wh..opq",
            "a/.git/index",
            "a\0b",
            "",
        ] {
            assert!(!path_ok(s), "{s}");
        }
        assert!(path_ok("src/abc/.gitignore"));
        assert!(link_ok("a/b/link", "../../dir/target"));
        assert!(!link_ok("a/link", "../../dir/target"));
        assert!(!link_ok("a", "/abs"));
        assert!(!link_ok("dir/ref", "alias/../../outside"));
        assert!(!link_ok("dir/ref", "../.git/config"));
        assert!(!link_ok("dir/ref", "../.wh.hidden"));
        assert!(link_ok("dir/ref", "../sibling/target"));
        assert!(!link_ok("a", "bad\0link"));
    }

    #[test]
    fn object_batches_respect_all_admission_limits() {
        let file = |size| SnapshotFile {
            rel_path: "file".into(),
            fs_kind: "regular".into(),
            size,
            content_digest: String::new(),
        };
        assert_eq!(small_count(&vec![file(1); 129]), 128);
        assert_eq!(small_count(&vec![file(OBJECT_CAP); 128]), 28);
        assert_eq!(small_count(&[file(0), file(OBJECT_CAP + 1)]), 1);
        assert_eq!(small_count(&[file(OBJECT_CAP + 1)]), 0);
    }

    #[tokio::test]
    async fn tar_has_exact_checksums_padding_and_byte_length_for_long_names() {
        let owner = (1000, 1000);
        let long = "中文".repeat(42);
        let p = pax("path", &long);
        assert_eq!(
            p.split_once(' ').unwrap().0.parse::<usize>().unwrap(),
            p.len()
        );
        let mut output = Vec::new();
        entry(&mut output, &long, "", b'0', 0o644, 3, owner)
            .await
            .unwrap();
        assert_eq!(output[156], b'x');
        assert_eq!(&output[BLOCK..BLOCK + p.len()], p.as_bytes());
        let block = &output[2 * BLOCK..];
        assert_eq!(block[156], b'0');
        assert_eq!(&block[257..265], b"ustar\x0000");
        let n = u64::from_str_radix(std::str::from_utf8(&block[148..154]).unwrap(), 8).unwrap();
        let sum: u64 = block
            .iter()
            .enumerate()
            .map(|(i, &b)| u64::from(if (148..156).contains(&i) { b' ' } else { b }))
            .sum();
        assert_eq!(sum, n);
        output.extend_from_slice(b"abc");
        pad(&mut output, 3).await.unwrap();
        assert_eq!(output.len(), 4 * BLOCK);
        assert!(header("a", "", b'0', 0o644, u64::MAX, owner).is_err());
    }
}
