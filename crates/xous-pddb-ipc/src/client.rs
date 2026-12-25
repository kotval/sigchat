use std::io::{self, Read, Write};

use num_traits::ToPrimitive;
use xous::{CID, Message, send_message};
use xous_ipc::Buffer;

use crate::api::{
    ApiToken, DICT_NAME_LEN, Error, ErrorKind, KEY_NAME_LEN, MAX_PDDBKLISTLEN, Opcode, PDDB_BUF_DATA_LEN,
    PDDB_PAGE_LEN, PddbBuf, PddbDictRequest, PddbKeyList, PddbKeyRequest, PddbRequestCode, PddbRetcode,
    SERVER_NAME_PDDB, SERVER_NAME_PDDB_POLLER, WRITE_TRUNCATE, WRITE_TRUNCATED,
};

#[derive(Debug)]
pub struct PddbClient {
    main_conn: CID,
    poller_conn: CID,
}

impl PddbClient {
    pub fn new() -> Result<Self, Error> {
        let xns = xous_names::XousNames::new()
            .map_err(|e| Error::new(ErrorKind::Ipc, format!("XousNames::new failed: {:?}", e)))?;
        let main_conn = xns
            .request_connection_blocking(SERVER_NAME_PDDB)
            .map_err(|e| Error::new(ErrorKind::Ipc, format!("connect to PDDB main server: {:?}", e)))?;
        let poller_conn = xns
            .request_connection_blocking(SERVER_NAME_PDDB_POLLER)
            .map_err(|e| Error::new(ErrorKind::Ipc, format!("connect to PDDB mount poller: {:?}", e)))?;
        Ok(Self { main_conn, poller_conn })
    }

    pub fn is_mounted(&self) -> bool {
        match send_message(self.poller_conn, Message::new_blocking_scalar(0, 0, 0, 0, 0)) {
            Ok(xous::Result::Scalar1(v)) => v != 0,
            _ => false,
        }
    }

    pub fn try_mount(&self) -> Result<bool, Error> {
        let resp = send_message(
            self.main_conn,
            Message::new_blocking_scalar(Opcode::TryMount.to_usize().unwrap(), 0, 0, 0, 0),
        )
        .map_err(|e| Error::new(ErrorKind::Ipc, format!("TryMount: {:?}", e)))?;
        match resp {
            xous::Result::Scalar2(retcode, _) => Ok(retcode == 0),
            xous::Result::Scalar1(retcode) => Ok(retcode == 0),
            other => Err(Error::new(ErrorKind::Ipc, format!("TryMount: {:?}", other))),
        }
    }

    pub fn open(&self, dict: &str, key: &str, opts: OpenOptions) -> Result<KeyHandle<'_>, Error> {
        if dict.len() > DICT_NAME_LEN - 1 {
            return Err(Error::new(ErrorKind::InvalidInput, "dictionary name too long"));
        }
        if key.len() > KEY_NAME_LEN - 1 {
            return Err(Error::new(ErrorKind::InvalidInput, "key name too long"));
        }

        let request = PddbKeyRequest {
            basis_specified: false,
            basis: String::new(),
            dict: dict.to_string(),
            key: key.to_string(),
            token: None,
            create_dict: opts.create_dict,
            create_key: opts.create_key,
            alloc_hint: opts.alloc_hint.map(|h| h as u64),
            cb_sid: None,
            result: PddbRequestCode::Uninit,
        };
        let mut buf =
            Buffer::into_buf(request).map_err(|_| Error::new(ErrorKind::Ipc, "Buffer::into_buf"))?;
        buf.lend_mut(self.main_conn, Opcode::KeyRequest.to_u32().unwrap())
            .map_err(|_| Error::new(ErrorKind::Ipc, "lend_mut KeyRequest"))?;
        let response: PddbKeyRequest = buf
            .to_original::<PddbKeyRequest, _>()
            .map_err(|_| Error::new(ErrorKind::Ipc, "to_original KeyRequest"))?;

        match response.result {
            PddbRequestCode::NoErr => {
                let token = response
                    .token
                    .ok_or_else(|| Error::new(ErrorKind::Internal, "server returned no token"))?;
                Ok(KeyHandle {
                    conn: self.main_conn,
                    token,
                    pos: 0,
                    buf: Buffer::new(core::mem::size_of::<PddbBuf>()),
                })
            }
            PddbRequestCode::AccessDenied => {
                Err(Error::new(ErrorKind::AccessDenied, "dict/key access denied"))
            }
            PddbRequestCode::NotMounted => Err(Error::new(ErrorKind::NotMounted, "PDDB not mounted")),
            PddbRequestCode::NoFreeSpace => Err(Error::new(ErrorKind::NoFreeSpace, "out of space")),
            PddbRequestCode::NotFound => Err(Error::new(ErrorKind::NotFound, "dict/key not found")),
            other => Err(Error::new(ErrorKind::Internal, format!("KeyRequest: {:?}", other))),
        }
    }

    /// Makes `value` the whole contents of a key, and creates the key if it is missing.
    ///
    /// Every call that changes the PDDB writes several FLASH pages, so a value that fits in one page is
    /// replaced with a single call. Longer ones are deleted first: overwriting them page by page could leave
    /// a mix of old and new data if the power fails.
    pub fn put(&self, dict: &str, key: &str, value: &[u8]) -> Result<(), Error> {
        let mut opts = OpenOptions::create_all();
        if value.len() < PDDB_PAGE_LEN {
            opts.alloc_hint = Some(reservation(value.len()));
            if self.open(dict, key, opts)?.replace(value).map_err(write_error)? {
                return Ok(());
            }
            // this PDDB cannot truncate, so the end of a longer old value may still be there
        }
        match self.delete_key(dict, key) {
            Err(e) if e.kind != ErrorKind::NotFound => return Err(e),
            _ => {}
        }
        // no reservation: allocating the pages ahead costs more writes than adding them one by one
        opts.alloc_hint = None;
        let mut handle = self.open(dict, key, opts)?;
        // whole pages, because a write that ends inside a page makes the next one write that page again
        for page in value.chunks(PDDB_PAGE_LEN) {
            handle.write_all(page).map_err(write_error)?;
        }
        Ok(())
    }

    pub fn delete_key(&self, dict: &str, key: &str) -> Result<(), Error> {
        let request = PddbKeyRequest {
            basis_specified: false,
            basis: String::new(),
            dict: dict.to_string(),
            key: key.to_string(),
            token: None,
            create_dict: false,
            create_key: false,
            alloc_hint: None,
            cb_sid: None,
            result: PddbRequestCode::Uninit,
        };
        let mut buf =
            Buffer::into_buf(request).map_err(|_| Error::new(ErrorKind::Ipc, "Buffer::into_buf"))?;
        buf.lend_mut(self.main_conn, Opcode::DeleteKey.to_u32().unwrap())
            .map_err(|_| Error::new(ErrorKind::Ipc, "lend_mut DeleteKey"))?;
        let response: PddbKeyRequest = buf
            .to_original::<PddbKeyRequest, _>()
            .map_err(|_| Error::new(ErrorKind::Ipc, "to_original DeleteKey"))?;
        match response.result {
            PddbRequestCode::NoErr => Ok(()),
            PddbRequestCode::NotFound => Err(Error::new(ErrorKind::NotFound, "key not found")),
            PddbRequestCode::NotMounted => Err(Error::new(ErrorKind::NotMounted, "PDDB not mounted")),
            other => Err(Error::new(ErrorKind::Internal, format!("DeleteKey: {:?}", other))),
        }
    }

    pub fn delete_dict(&self, dict: &str) -> Result<(), Error> {
        let request = PddbKeyRequest {
            basis_specified: false,
            basis: String::new(),
            dict: dict.to_string(),
            key: String::new(),
            token: None,
            create_dict: false,
            create_key: false,
            alloc_hint: None,
            cb_sid: None,
            result: PddbRequestCode::Uninit,
        };
        let mut buf =
            Buffer::into_buf(request).map_err(|_| Error::new(ErrorKind::Ipc, "Buffer::into_buf"))?;
        buf.lend_mut(self.main_conn, Opcode::DeleteDict.to_u32().unwrap())
            .map_err(|_| Error::new(ErrorKind::Ipc, "lend_mut DeleteDict"))?;
        let response: PddbKeyRequest = buf
            .to_original::<PddbKeyRequest, _>()
            .map_err(|_| Error::new(ErrorKind::Ipc, "to_original DeleteDict"))?;
        match response.result {
            PddbRequestCode::NoErr => Ok(()),
            PddbRequestCode::NotFound => Ok(()),
            PddbRequestCode::NotMounted => Err(Error::new(ErrorKind::NotMounted, "PDDB not mounted")),
            other => Err(Error::new(ErrorKind::Internal, format!("DeleteDict: {:?}", other))),
        }
    }

    pub fn list_keys(&self, dict: &str) -> Result<Vec<String>, Error> {
        if dict.len() > DICT_NAME_LEN - 1 {
            return Err(Error::new(ErrorKind::InvalidInput, "dict name too long"));
        }

        let token = random_token_4();
        let request = PddbDictRequest {
            basis_specified: false,
            basis: String::new(),
            dict: dict.to_string(),
            key: String::new(),
            index: 0,
            token,
            code: PddbRequestCode::Uninit,
            bulk_limit: None,
            key_count: 0,
            found_key_count: 0,
        };
        let resp = self.dict_request_send(request, Opcode::KeyCountInDict)?;
        match resp.code {
            PddbRequestCode::NoErr => {}
            PddbRequestCode::NotFound => {
                return Err(Error::new(ErrorKind::NotFound, "dictionary not found"));
            }
            PddbRequestCode::NotMounted => {
                return Err(Error::new(ErrorKind::NotMounted, "PDDB not mounted"));
            }
            other => {
                return Err(Error::new(ErrorKind::Internal, format!("KeyCountInDict: {:?}", other)));
            }
        }

        let mut keys = Vec::new();
        loop {
            let req = PddbKeyList {
                token,
                end: false,
                retcode: PddbRetcode::Uninit,
                data: [0u8; MAX_PDDBKLISTLEN],
            };
            let mut buf =
                Buffer::into_buf(req).map_err(|_| Error::new(ErrorKind::Ipc, "Buffer::into_buf KeyList"))?;
            buf.lend_mut(self.main_conn, Opcode::ListKeyV2.to_u32().unwrap())
                .map_err(|_| Error::new(ErrorKind::Ipc, "lend_mut ListKeyV2"))?;
            let response: PddbKeyList = buf
                .to_original::<PddbKeyList, _>()
                .map_err(|_| Error::new(ErrorKind::Ipc, "to_original KeyList"))?;

            match response.retcode {
                PddbRetcode::Ok => {}
                PddbRetcode::AccessDenied => {
                    return Err(Error::new(ErrorKind::AccessDenied, "key list locked by another process"));
                }
                other => {
                    return Err(Error::new(ErrorKind::Internal, format!("ListKeyV2: {:?}", other)));
                }
            }

            let mut idx = 0;
            while idx < MAX_PDDBKLISTLEN && response.data[idx] != 0 {
                let strlen = response.data[idx] as usize;
                idx += 1;
                if idx + strlen > MAX_PDDBKLISTLEN {
                    return Err(Error::new(ErrorKind::Internal, "key list overran buffer"));
                }
                let name = std::str::from_utf8(&response.data[idx..idx + strlen])
                    .map_err(|_| Error::new(ErrorKind::Internal, "key name not utf-8"))?;
                keys.push(name.to_string());
                idx += strlen;
            }

            if response.end {
                break;
            }
        }

        Ok(keys)
    }

    fn dict_request_send(&self, request: PddbDictRequest, op: Opcode) -> Result<PddbDictRequest, Error> {
        let mut buf =
            Buffer::into_buf(request).map_err(|_| Error::new(ErrorKind::Ipc, "Buffer::into_buf"))?;
        buf.lend_mut(self.main_conn, op.to_u32().unwrap())
            .map_err(|_| Error::new(ErrorKind::Ipc, format!("lend_mut {:?}", op)))?;
        buf.to_original::<PddbDictRequest, _>()
            .map_err(|_| Error::new(ErrorKind::Ipc, "to_original DictRequest"))
    }
}

impl Drop for PddbClient {
    fn drop(&mut self) {
        // SAFETY: `xous::disconnect` is unsafe because it makes the
        // CID invalid for any concurrent users. Here, `&mut self`
        // gives exclusive access to both CIDs (no other handle can
        // call into them after Drop begins) and the function returns
        // immediately after — no later code in this Drop touches
        // either CID.
        unsafe {
            let _ = xous::disconnect(self.main_conn);
            let _ = xous::disconnect(self.poller_conn);
        }
    }
}

#[derive(Default, Clone, Copy)]
pub struct OpenOptions {
    pub create_dict: bool,
    pub create_key: bool,
    pub alloc_hint: Option<usize>,
}

impl OpenOptions {
    pub fn create_all() -> Self { Self { create_dict: true, create_key: true, alloc_hint: None } }
}

/// Space to reserve for a value shorter than a page. The room to grow saves moving the key when a record gets
/// a little longer.
fn reservation(len: usize) -> usize { (len + len / 4 + 32).min(PDDB_PAGE_LEN - 1) }

fn write_error(e: io::Error) -> Error {
    let kind = match e.kind() {
        io::ErrorKind::OutOfMemory => ErrorKind::NoFreeSpace,
        io::ErrorKind::PermissionDenied => ErrorKind::AccessDenied,
        _ => ErrorKind::Internal,
    };
    Error::new(kind, format!("write: {}", e))
}

pub struct KeyHandle<'a> {
    conn: CID,
    token: ApiToken,
    pos: u64,
    buf: Buffer<'a>,
}

impl<'a> Read for KeyHandle<'a> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if buf.is_empty() {
            return Ok(0);
        }
        let readlen = {
            let pbuf = PddbBuf::from_slice_mut(self.buf.as_mut());
            pbuf.token = self.token;
            let n = if buf.len() <= PDDB_BUF_DATA_LEN { buf.len() } else { PDDB_BUF_DATA_LEN };
            pbuf.len = n as u16;
            pbuf.retcode = PddbRetcode::Uninit;
            pbuf.position = self.pos;
            n
        };
        self.buf
            .lend_mut(self.conn, Opcode::ReadKey.to_u32().unwrap())
            .map_err(|_| io::Error::other("lend_mut ReadKey"))?;
        let pbuf = PddbBuf::from_slice_mut(self.buf.as_mut());
        match pbuf.retcode {
            PddbRetcode::Ok => {
                let got = pbuf.len as usize;
                if got > readlen {
                    return Err(io::Error::other("server returned more data than requested"));
                }
                buf[..got].copy_from_slice(&pbuf.data[..got]);
                self.pos += got as u64;
                Ok(got)
            }
            PddbRetcode::UnexpectedEof => Ok(0),
            PddbRetcode::BasisLost => Err(io::Error::new(io::ErrorKind::BrokenPipe, "basis lost")),
            PddbRetcode::AccessDenied => {
                Err(io::Error::new(io::ErrorKind::PermissionDenied, "access denied"))
            }
            other => Err(io::Error::other(format!("ReadKey retcode {:?}", other))),
        }
    }
}

impl<'a> KeyHandle<'a> {
    /// Overwrites the key from its start and ends it after `value`, which must fit in one message. Returns
    /// false if the PDDB wrote the data but does not know how to shorten a key.
    fn replace(&mut self, value: &[u8]) -> io::Result<bool> {
        assert!(value.len() <= PDDB_BUF_DATA_LEN);
        self.pos = 0;
        let written = self.send(value, WRITE_TRUNCATE)?;
        if written != value.len() {
            return Err(io::Error::other("server wrote less than supplied"));
        }
        Ok(PddbBuf::from_slice_mut(self.buf.as_mut()).flags == WRITE_TRUNCATED)
    }

    fn send(&mut self, buf: &[u8], flags: u8) -> io::Result<usize> {
        let writelen = {
            let pbuf = PddbBuf::from_slice_mut(self.buf.as_mut());
            pbuf.token = self.token;
            let n = if buf.len() <= PDDB_BUF_DATA_LEN { buf.len() } else { PDDB_BUF_DATA_LEN };
            pbuf.data[..n].copy_from_slice(&buf[..n]);
            pbuf.len = n as u16;
            pbuf.flags = flags;
            pbuf.retcode = PddbRetcode::Uninit;
            pbuf.position = self.pos;
            n
        };
        self.buf
            .lend_mut(self.conn, Opcode::WriteKey.to_u32().unwrap())
            .map_err(|_| io::Error::other("lend_mut WriteKey"))?;
        let pbuf = PddbBuf::from_slice_mut(self.buf.as_mut());
        match pbuf.retcode {
            PddbRetcode::Ok => {
                let wrote = pbuf.len as usize;
                if wrote > writelen {
                    return Err(io::Error::other("server reported writing more than supplied"));
                }
                self.pos += wrote as u64;
                Ok(wrote)
            }
            PddbRetcode::DiskFull => Err(io::Error::new(io::ErrorKind::OutOfMemory, "disk full")),
            PddbRetcode::BasisLost => Err(io::Error::new(io::ErrorKind::BrokenPipe, "basis lost")),
            PddbRetcode::AccessDenied => {
                Err(io::Error::new(io::ErrorKind::PermissionDenied, "access denied"))
            }
            other => Err(io::Error::other(format!("WriteKey retcode {:?}", other))),
        }
    }
}

impl<'a> Write for KeyHandle<'a> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        if buf.is_empty() { Ok(0) } else { self.send(buf, 0) }
    }

    fn flush(&mut self) -> io::Result<()> { Ok(()) }
}

impl<'a> Drop for KeyHandle<'a> {
    fn drop(&mut self) {
        let _ = send_message(
            self.conn,
            Message::new_blocking_scalar(
                Opcode::KeyDrop.to_usize().unwrap(),
                self.token[0] as usize,
                self.token[1] as usize,
                self.token[2] as usize,
                0,
            ),
        );
    }
}

fn random_token_4() -> [u32; 4] { xous::create_server_id().expect("create_server_id").to_array() }
