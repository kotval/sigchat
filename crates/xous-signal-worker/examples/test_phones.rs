//! Plays the phones for tests/chat: registers accounts on the test server and approves
//! sigchat as their linked device. Takes one command per line and answers with one line:
//!
//!   register <name> <number>   ->  registered <name> <account identifier>
//!   approve <name> <address>   ->  approved <name>
//!
//! A command that fails is answered with `error <reason>`. The accounts are lost when it ends.

use std::collections::HashMap;
use std::io::BufRead;
use std::sync::Arc;
use std::thread;

use async_executor::LocalExecutor;
use futures_lite::future::block_on;
use presage::Manager;
use presage::libsignal_service::prelude::phonenumber;
use presage::libsignal_service::transport;
use presage::manager::{Registered, RegistrationOptions};
use presage_store_pddb::PddbStore;
use xous_signal_worker::server;

type Phone = Manager<PddbStore, Registered>;
type Failure = Box<dyn std::error::Error>;

async fn register(number: &str) -> Result<Phone, Failure> {
    let options = RegistrationOptions {
        signal_servers: server::signal_servers(),
        phone_number: phonenumber::parse(None, number)?,
        use_voice_call: false,
        captcha: None,
        force: true,
    };
    let phone = Manager::register(PddbStore::with_mock_backend(), options).await?;
    // Flatline sends no SMS: the code is the end of the number.
    let code = number.get(number.len().saturating_sub(6)..).ok_or("not a number")?;
    Ok(phone.confirm_verification_code(code).await?)
}

async fn answer(phones: &mut HashMap<String, Phone>, line: &str) -> Result<String, Failure> {
    let words: Vec<&str> = line.split_whitespace().collect();
    match words[..] {
        ["register", name, number] => {
            let phone = register(number).await?;
            let aci = phone.registration_data().service_ids.aci;
            phones.insert(name.into(), phone);
            Ok(format!("registered {name} {aci}"))
        }
        ["approve", name, address] => {
            let phone = phones.get_mut(name).ok_or("no such phone")?;
            phone.link_secondary(address.parse()?).await?;
            Ok(format!("approved {name}"))
        }
        _ => Err("unknown command".into()),
    }
}

async fn serve() {
    let mut phones = HashMap::new();
    for line in std::io::stdin().lock().lines() {
        let line = line.expect("stdin should be text");
        match answer(&mut phones, &line).await {
            Ok(text) => println!("{text}"),
            Err(e) => println!("error {}", format!("{e:?}").replace('\n', " ")),
        }
    }
}

fn main() {
    // presage's futures are too large for the main thread's stack.
    let phones = thread::Builder::new().stack_size(16 << 20).spawn(|| {
        let executor: &'static LocalExecutor<'static> = Box::leak(Box::new(LocalExecutor::new()));
        transport::set_http_client(Arc::new(server::http_client("sigchat-test".into())));
        transport::set_task_spawner(Box::new(|task| executor.spawn(task).detach()));
        presage::set_executor(executor);
        block_on(executor.run(serve()));
    });
    phones.expect("spawn").join().expect("the phones should not panic");
}
