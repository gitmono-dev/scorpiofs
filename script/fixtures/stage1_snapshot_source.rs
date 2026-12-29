use std::{
    collections::BTreeMap,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
};

use axum::{
    body::{Body, Bytes},
    extract::{Path, Query, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use mst2_codec::{
    chunkmap::{ChunkLeaf, ChunkMap, CHUNK_SIZE},
    descriptor::ServingDescriptor,
    metapage::{page_id, Entry, EntryKind, Page},
    treeframe::{ChunkPayload, EndPayload, MetaPayload, ObjectPayload, OBJECT_MAX_RAW},
};
use scorpiofs::snapshot::{durable::digest_of, frames::parse_digest};
use serde_json::{json, Value};
fn hash(bytes: &[u8]) -> [u8; 32] {
    parse_digest(&digest_of(bytes)).unwrap()
}
fn id(bytes: &[u8; 32]) -> String {
    format!("sha256:{}", hex::encode(bytes))
}
fn checked_wire_path(path: &str) -> Result<&str, (StatusCode, Json<Value>)> {
    if mst2_codec::descriptor::validate_scope(path).is_err() {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(
                json!({"error":{"code":"INVALID_REQUEST","message":"invalid scope-relative HTTP path","request_id":"strict-content-path","retryable":false}}),
            ),
        ));
    }
    Ok(path)
}
fn base64(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::new();
    for part in bytes.chunks(3) {
        let bits = ((part[0] as u32) << 16)
            | ((part.get(1).copied().unwrap_or(0) as u32) << 8)
            | part.get(2).copied().unwrap_or(0) as u32;
        out.push(TABLE[(bits >> 18) as usize] as char);
        out.push(TABLE[((bits >> 12) & 63) as usize] as char);
        out.push(if part.len() > 1 {
            TABLE[((bits >> 6) & 63) as usize] as char
        } else {
            '='
        });
        out.push(if part.len() > 2 {
            TABLE[(bits & 63) as usize] as char
        } else {
            '='
        });
    }
    out
}

use std::{fs, os::unix::fs::PermissionsExt};
#[derive(Default)]
struct Tree {
    parent: Option<Arc<Tree>>,
    removed: std::collections::BTreeSet<String>,
    pages: BTreeMap<String, Vec<Entry>>,
    bodies: BTreeMap<String, Vec<u8>>,
    maps: BTreeMap<String, (ChunkMap, ChunkLeaf)>,
}
impl Tree {
    fn page(&self, key: &str) -> Option<&Vec<Entry>> {
        if self.removed.contains(key) {
            return None;
        }
        self.pages
            .get(key)
            .or_else(|| self.parent.as_ref()?.page(key))
    }
    fn body(&self, key: &str) -> &Vec<u8> {
        assert!(!self.removed.contains(key));
        self.bodies
            .get(key)
            .unwrap_or_else(|| self.parent.as_ref().unwrap().body(key))
    }
    fn store_map(&mut self, key: &str, data: &[u8], digest: [u8; 32]) {
        if data.len() > 262144 {
            let leaf = ChunkLeaf {
                page_index: 0,
                chunk_sha256: data.chunks(CHUNK_SIZE as usize).map(hash).collect(),
            };
            let map = ChunkMap::new(digest, data.len() as u64, leaf.leaf_hash().unwrap()).unwrap();
            assert_eq!(map.page_count, 1);
            self.maps.insert(key.to_string(), (map, leaf));
        }
    }
    fn chunks_for(&self, key: &str) -> &(ChunkMap, ChunkLeaf) {
        assert!(!self.removed.contains(key));
        if self.bodies.contains_key(key) {
            &self.maps[key]
        } else {
            self.parent.as_ref().unwrap().chunks_for(key)
        }
    }
    // The replay changes regular files only in the MST/2 namespace. Keep old
    // views addressable, sharing all unmodified pages and object bodies.
    fn patch(&mut self, key: &str, mode: &str, data: &str) {
        assert!(key.starts_with('/') && checked_wire_path(key).is_ok());
        let (prefix, tail) = key.rsplit_once('/').unwrap();
        let mut entry = match mode {
            "000000" => {
                self.removed.insert(key.into());
                None
            }
            "100644" | "100755" => {
                let kind = if mode == "100755" {
                    EntryKind::Executable
                } else {
                    EntryKind::Regular
                };
                let bytes = hex::decode(data).unwrap();
                assert!(bytes.len() <= CHUNK_SIZE as usize);
                self.store_map(key, &bytes, hash(&bytes));
                let e = Entry::file(kind, tail.as_bytes(), bytes.len() as u64, hash(&bytes));
                self.bodies.insert(key.into(), bytes);
                Some(e)
            }
            _ => panic!("unexpected change outside the sealed Rust series"),
        };
        let mut path = prefix;
        let mut name = tail;
        loop {
            let dir = if path.is_empty() { "/" } else { path };
            let mut rows = self.page(dir).cloned().unwrap_or_default();
            rows.retain(|e| e.name.as_slice() != name.as_bytes());
            if let Some(e) = entry.take() {
                rows.push(e);
            }
            rows.sort_by(|a, b| a.name.cmp(&b.name));
            let root = page_id(&Page::build(&rows).unwrap());
            let empty = rows.is_empty();
            self.pages.insert(dir.into(), rows);
            if path.is_empty() {
                break;
            }
            (path, name) = path.rsplit_once('/').unwrap();
            if empty {
                self.removed.insert(dir.into());
            } else {
                self.removed.remove(dir);
                entry = Some(Entry::dir(name.as_bytes(), root));
            }
        }
    }
    fn scan(&mut self, dir: &std::path::Path, wire: &str) -> [u8; 32] {
        let mut names = fs::read_dir(dir)
            .unwrap()
            .map(|x| x.unwrap().file_name().into_string().unwrap())
            .collect::<Vec<_>>();
        names.sort();
        let mut entries = Vec::new();
        for name in names {
            if name == ".git" {
                continue;
            }
            let path = dir.join(&name);
            let key = format!("{}/{}", wire.trim_end_matches('/'), name);
            let meta = fs::symlink_metadata(&path).unwrap();
            if meta.is_dir() {
                entries.push(Entry::dir(name.as_bytes(), self.scan(&path, &key)));
                continue;
            }
            let (kind, data) = if meta.is_symlink() {
                (
                    EntryKind::Symlink,
                    fs::read_link(&path)
                        .unwrap()
                        .as_os_str()
                        .as_encoded_bytes()
                        .to_vec(),
                )
            } else {
                let k = if meta.permissions().mode() & 0o111 != 0 {
                    EntryKind::Executable
                } else {
                    EntryKind::Regular
                };
                (k, fs::read(&path).unwrap())
            };
            let digest = hash(&data);
            entries.push(Entry::file(
                kind,
                name.as_bytes(),
                data.len() as u64,
                digest,
            ));
            self.store_map(&key, &data, digest);
            self.bodies.insert(key, data);
        }
        let id = page_id(&Page::build(&entries).unwrap());
        self.pages.insert(wire.to_string(), entries);
        id
    }
}
struct Fixture {
    descriptor: ServingDescriptor,
    tree: Arc<Tree>,
    views: BTreeMap<String, Box<Fixture>>,
    objects: bool,
    authorization_epoch: u64,
    logical: AtomicUsize,
    object_calls: AtomicUsize,
    distinct: std::sync::Mutex<BTreeMap<[u8; 32], (usize, usize)>>,
    chunk_calls: AtomicUsize,
    raw_calls: AtomicUsize,
    metadata_calls: AtomicUsize,
}
impl std::ops::Deref for Fixture {
    type Target = Tree;
    fn deref(&self) -> &Tree {
        &self.tree
    }
}
impl Fixture {
    fn view(&self, sid: &str) -> &Fixture {
        if sid == self.sid() {
            self
        } else {
            &self.views[sid]
        }
    }
    fn series(&self) -> impl Iterator<Item = &Fixture> {
        std::iter::once(self).chain(self.views.values().map(Box::as_ref))
    }
    fn sid(&self) -> String {
        id(&self.descriptor.snapshot_id().unwrap())
    }
    fn frame(
        &self,
        request: &[u8],
        bytes: Vec<u8>,
        items: usize,
        units: usize,
        logical: usize,
    ) -> Response {
        self.frame_response(
            request,
            self.frame_bytes(request, bytes, items, units, logical),
        )
    }
    fn frame_bytes(
        &self,
        request: &[u8],
        mut bytes: Vec<u8>,
        items: usize,
        units: usize,
        logical: usize,
    ) -> Vec<u8> {
        bytes.extend(
            EndPayload {
                request_item_count: items as u32,
                unique_unit_count: units as u32,
                logical_bytes: logical as u64,
                request_body_sha256: hash(request),
            }
            .encode(7, 1),
        );
        bytes
    }
    fn frame_response(&self, request: &[u8], bytes: Vec<u8>) -> Response {
        Response::builder()
            .header("content-type", "application/vnd.mega.treeframe;version=2")
            .header("x-mega-snapshot-id", self.sid())
            .header("x-mega-request-digest", digest_of(request))
            .body(Body::from(bytes))
            .unwrap()
    }
}
async fn caps(State(f): State<Arc<Fixture>>) -> Json<Value> {
    let mut value: Value = serde_json::from_str(include_str!(
        "../../tests/fixtures/mst2_capabilities_0_2_1.json"
    ))
    .unwrap();
    value["features"]["small_objects"] = json!(f.objects);
    Json(value)
}
async fn resolve(State(f): State<Arc<Fixture>>, Json(req): Json<Value>) -> Json<Value> {
    let f = if let Some(view) = req["target"]["view_id"].as_str() {
        f.series()
            .find(|v| id(&v.descriptor.namespace_view_id) == view)
            .expect("unrecognised fixture view")
    } else {
        &*f
    };
    Json(
        json!({"descriptor":{"schema_version":2,"metadata_codec":1,"instance_id":uuid::Uuid::from_bytes(f.descriptor.instance_uuid).to_string(),"namespace_view_id":id(&f.descriptor.namespace_view_id),"scope":"/project","materialization_policy":1,"fs_semantics":1,"access_projection":0,"metadata_root":id(&f.descriptor.metadata_root),"snapshot_id":f.sid()},"publication_sequence":"7","writer_epoch":"3","lease_id":"hydrate-lease","lease_expires_at":"2099-01-01T00:00:00Z","authorization_epoch":f.authorization_epoch.to_string(),"resolved_at":"2026-10-05T00:00:00Z","delivery":req["delivery"]}),
    )
}
async fn metadata(State(f): State<Arc<Fixture>>, Path(sid): Path<String>, body: Bytes) -> Response {
    let f = f.view(&sid);
    f.metadata_calls.fetch_add(1, Ordering::SeqCst);
    let value: Value = serde_json::from_slice(&body).unwrap();
    let items = value["items"].as_array().unwrap();
    let mut unique = BTreeMap::new();
    for item in items {
        let route: Vec<u8> = serde_json::from_value(item["route"].clone()).unwrap();
        let entries = f.page(item["directory_path"].as_str().unwrap()).unwrap();
        let pages = Page::pages_along_route(entries, &route).unwrap();
        assert_eq!(item["expected_digest"], id(&page_id(pages.last().unwrap())));
        for bytes in pages {
            unique.insert(page_id(&bytes), bytes);
        }
    }
    let pages: Vec<_> = unique.into_iter().collect();
    let logical = pages.iter().map(|(_, bytes)| bytes.len() as u64).sum();

    let mut bytes = vec![];
    let mut sequence = 0;
    for part in pages.chunks(48) {
        bytes.extend(
            MetaPayload {
                pages: part.to_vec(),
            }
            .encode(7, sequence)
            .unwrap(),
        );
        sequence += 1;
    }
    bytes.extend(
        EndPayload {
            request_item_count: items.len() as u32,
            unique_unit_count: pages.len() as u32,
            logical_bytes: logical,
            request_body_sha256: hash(&body),
        }
        .encode(7, sequence),
    );
    f.frame_response(&body, bytes)
}
async fn objects(State(f): State<Arc<Fixture>>, Path(sid): Path<String>, body: Bytes) -> Response {
    let f = f.view(&sid);
    assert!(f.objects);
    f.object_calls.fetch_add(1, Ordering::SeqCst);
    let value: Value = serde_json::from_slice(&body).unwrap();
    let items = value["items"].as_array().unwrap();
    assert!(items.len() <= 128);
    let mut units = Vec::new();
    for item in items {
        let path = match checked_wire_path(item["path"].as_str().unwrap()) {
            Ok(path) => path,
            Err(response) => return response.into_response(),
        };
        let bytes = f.body(path);
        assert_eq!(item["expected_digest"], digest_of(bytes));
        let digest = hash(bytes);
        f.distinct
            .lock()
            .unwrap()
            .entry(digest)
            .or_insert((bytes.len(), 0))
            .1 += 1;
        units.push((digest, bytes.clone()));
    }
    let logical = units.iter().map(|(_, bytes)| bytes.len()).sum();
    assert!(logical <= 7 * 1024 * 1024);

    f.logical.fetch_add(logical, Ordering::Relaxed);
    let mut bytes = Vec::new();
    let mut frame_objects = Vec::new();
    let mut raw_size = 4;
    let mut sequence = 0;
    for unit in units {
        let unit_size = 40 + unit.1.len();
        if raw_size + unit_size > OBJECT_MAX_RAW {
            bytes.extend(
                ObjectPayload {
                    objects: std::mem::take(&mut frame_objects),
                }
                .encode(7, sequence)
                .unwrap(),
            );
            sequence += 1;
            raw_size = 4;
        }
        raw_size += unit_size;
        frame_objects.push(unit);
    }
    if !frame_objects.is_empty() {
        bytes.extend(
            ObjectPayload {
                objects: frame_objects,
            }
            .encode(7, sequence)
            .unwrap(),
        );
        sequence += 1;
    }
    bytes.extend(
        EndPayload {
            request_item_count: items.len() as u32,
            unique_unit_count: items.len() as u32,
            logical_bytes: logical as u64,
            request_body_sha256: hash(&body),
        }
        .encode(7, sequence),
    );
    f.frame_response(&body, bytes)
}
async fn map(
    State(f): State<Arc<Fixture>>,
    Path(sid): Path<String>,
    Query(query): Query<BTreeMap<String, String>>,
) -> Response {
    let f = f.view(&sid);
    let path = match checked_wire_path(&query["path"]) {
        Ok(path) => path,
        Err(response) => return response.into_response(),
    };
    let (map, _) = f.chunks_for(path);
    assert_eq!(query["expected_digest"], id(&map.file_content_id));
    Json(
            json!({"snapshot_id":f.sid(),"path":path,"map":{"schema_version":2,"file_content_id":id(&map.file_content_id),"file_size":map.file_size.to_string(),"chunk_size":CHUNK_SIZE,"chunk_count":map.chunk_count.to_string(),"page_count":"1","pages_root":id(&map.pages_root),"map_id":id(&map.map_id())}}),
        ).into_response()
}
async fn leaf(
    State(f): State<Arc<Fixture>>,
    Path(sid): Path<String>,
    Query(query): Query<BTreeMap<String, String>>,
) -> Response {
    let f = f.view(&sid);
    let path = match checked_wire_path(&query["path"]) {
        Ok(path) => path,
        Err(response) => return response.into_response(),
    };
    let (map, leaf) = f.chunks_for(path);
    assert_eq!(query["map_id"], id(&map.map_id()));
    assert_eq!(query["page_index"], "0");
    Json(
            json!({"map_id":id(&map.map_id()),"page_index":"0","leaf_base64":base64(&leaf.encode().unwrap()),"proof":[]}),
        ).into_response()
}
async fn chunks(State(f): State<Arc<Fixture>>, Path(sid): Path<String>, body: Bytes) -> Response {
    let f = f.view(&sid);
    let value: Value = serde_json::from_slice(&body).unwrap();
    let items = value["items"].as_array().unwrap();
    assert_eq!(items.len(), 1);
    let item = &items[0];
    let path = match checked_wire_path(item["path"].as_str().unwrap()) {
        Ok(path) => path,
        Err(response) => return response.into_response(),
    };
    let (map, _) = f.chunks_for(path);
    let index: usize = item["chunk_index"].as_str().unwrap().parse().unwrap();
    let bytes = f.body(path).chunks(CHUNK_SIZE as usize).nth(index).unwrap();
    assert_eq!(item["expected_digest"], id(&map.file_content_id));
    assert_eq!(item["map_id"], id(&map.map_id()));
    f.chunk_calls.fetch_add(1, Ordering::SeqCst);

    f.logical.fetch_add(bytes.len(), Ordering::Relaxed);
    f.frame(
        &body,
        ChunkPayload {
            map_id: map.map_id(),
            file_content_id: map.file_content_id,
            chunk_index: index as u64,
            chunk_bytes: bytes.to_vec(),
        }
        .encode(7, 0)
        .unwrap(),
        1,
        1,
        bytes.len(),
    )
}
async fn blob(
    State(f): State<Arc<Fixture>>,
    Path(sid): Path<String>,
    Query(query): Query<BTreeMap<String, String>>,
) -> Response {
    let f = f.view(&sid);
    let path = match checked_wire_path(&query["path"]) {
        Ok(path) => path,
        Err(response) => return response.into_response(),
    };
    f.raw_calls.fetch_add(1, Ordering::SeqCst);
    let bytes = f.body(path);

    f.logical.fetch_add(bytes.len(), Ordering::Relaxed);
    Response::builder()
        .header("content-type", "application/octet-stream")
        .body(Body::from(bytes.clone()))
        .unwrap()
}

async fn stats(State(f): State<Arc<Fixture>>) -> Json<Value> {
    let mut keys = BTreeMap::new();
    let mut views = BTreeMap::new();
    for fixture in f.series() {
        views.insert(id(&fixture.descriptor.namespace_view_id), fixture.sid());
        for (digest, (len, n)) in fixture.distinct.lock().unwrap().iter() {
            keys.entry(*digest).or_insert((*len, 0usize)).1 += *n;
        }
    }
    let mut buckets = BTreeMap::new();
    for (_, n) in keys.values() {
        *buckets.entry(*n).or_insert(0usize) += 1;
    }
    Json(
        json!({"views":views,"unique_objects":keys.len(),"unique_bytes":keys.values().map(|(s,_)| s).sum::<usize>(),"object_items":keys.values().map(|(_,n)| n).sum::<usize>(),"freq":buckets,"content_bytes":f.series().map(|v| v.logical.load(Ordering::Relaxed)).sum::<usize>(),
    "objects":f.series().map(|v| v.object_calls.load(Ordering::Relaxed)).sum::<usize>(),"chunk":f.series().map(|v| v.chunk_calls.load(Ordering::Relaxed)).sum::<usize>(),
    "raw":f.series().map(|v| v.raw_calls.load(Ordering::Relaxed)).sum::<usize>(),"meta":f.series().map(|v| v.metadata_calls.load(Ordering::Relaxed)).sum::<usize>()}),
    )
}
fn make(tree: Arc<Tree>, root: [u8; 32], view: [u8; 32]) -> Fixture {
    Fixture {
        descriptor: ServingDescriptor {
            instance_uuid: [0x11; 16],
            namespace_view_id: view,
            scope: "/project".into(),
            metadata_root: root,
        },
        tree,
        views: Default::default(),
        objects: true,
        authorization_epoch: 11,
        logical: 0.into(),
        object_calls: 0.into(),
        distinct: Default::default(),
        chunk_calls: 0.into(),
        raw_calls: 0.into(),
        metadata_calls: 0.into(),
    }
}
#[tokio::main(worker_threads = 4)]
async fn main() {
    let mut tree = Tree::default();
    let root = tree.scan(std::path::Path::new(&std::env::args().nth(1).unwrap()), "/");
    eprintln!(
        "{} paths, {} directories, {} large",
        tree.bodies.len(),
        tree.pages.len(),
        tree.maps.len()
    );
    let mut fixture = make(Arc::new(tree), root, [0x22; 32]);
    if let Some(input) = std::env::args().nth(2) {
        type Step = (String, Vec<(String, String, String)>);
        let steps: Vec<Step> = serde_json::from_slice(&fs::read(input).unwrap()).unwrap();
        assert!(steps.len() <= 64);
        let mut parent = fixture.tree.clone();
        for (view, edits) in steps {
            let mut tree = Tree {
                parent: Some(parent),
                ..Tree::default()
            };
            for (key, mode, data) in edits {
                tree.patch(&key, &mode, &data);
            }
            let root = page_id(&Page::build(tree.page("/").unwrap()).unwrap());
            parent = Arc::new(tree);
            let next = make(parent.clone(), root, parse_digest(&view).unwrap());
            assert!(fixture.views.insert(next.sid(), Box::new(next)).is_none());
        }
    }
    let fixture = Arc::new(fixture);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    println!("http://{}", listener.local_addr().unwrap());
    let app = Router::new()
        .route("/stats", get(stats))
        .route("/api/v2/snapshots/capabilities", get(caps))
        .route("/api/v2/snapshots/resolve", post(resolve))
        .route("/api/v2/snapshots/{sid}/metadata/pages", post(metadata))
        .route("/api/v2/snapshots/{sid}/objects", post(objects))
        .route("/api/v2/snapshots/{sid}/chunk-map", get(map))
        .route("/api/v2/snapshots/{sid}/chunk-map/pages", get(leaf))
        .route("/api/v2/snapshots/{sid}/chunks", post(chunks))
        .route("/api/v2/snapshots/{sid}/blob", get(blob))
        .with_state(fixture);
    axum::serve(listener, app).await.unwrap()
}
