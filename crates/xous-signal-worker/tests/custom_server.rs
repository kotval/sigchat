//! Links sigchat's worker to an account on a test server and exchanges messages.
//! tests/signal-server/README.md says how to start the server and run this.

use std::future::Future;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use async_channel::Receiver;
use async_executor::LocalExecutor;
use futures::StreamExt;
use futures_lite::future::{block_on, or};
use presage::Manager;
use presage::libsignal_service::content::ContentBody;
use presage::libsignal_service::prelude::phonenumber;
use presage::libsignal_service::proto::DataMessage;
use presage::libsignal_service::protocol::{Aci, ServiceId};
use presage::libsignal_service::transport;
use presage::manager::{Registered, RegistrationOptions};
use presage::model::messages::Received;
use presage_store_pddb::PddbStore;
use xous_signal_worker::{Cmd, Event, run_signal_worker, server};

/// Prints what the client libraries log, which says why a connection ended.
struct Log(Instant);

impl log::Log for Log {
    fn enabled(&self, line: &log::Metadata) -> bool {
        let ours = ["xous_", "presage", "libsignal_service"];
        line.level() <= log::Level::Debug && ours.iter().any(|name| line.target().starts_with(name))
    }

    fn log(&self, line: &log::Record) {
        if self.enabled(line.metadata()) {
            let ms = self.0.elapsed().as_millis();
            eprintln!("  log {ms:>6} {} {}: {}", line.level(), line.target(), line.args());
        }
    }

    fn flush(&self) {}
}

type Phone = Manager<PddbStore, Registered>;

const STEP_LIMIT: Duration = Duration::from_secs(60);
const REPLIES: usize = 5;

fn now_ms() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).expect("the clock is past 1970").as_millis() as u64
}

async fn step<T>(name: &str, work: impl Future<Output = T>) -> T {
    let start = Instant::now();
    let limit = async {
        futures_timer::Delay::new(STEP_LIMIT).await;
        panic!("{name}: nothing after {STEP_LIMIT:?}")
    };
    let result = or(work, limit).await;
    println!("{:>6} ms  {name}", start.elapsed().as_millis());
    result
}

/// Waits for the event that `pick` accepts and passes over the others.
async fn event<T>(events: &Receiver<Event>, mut pick: impl FnMut(Event) -> Option<T>) -> T {
    loop {
        let event = events.recv().await.expect("the worker should be running");
        if let Some(found) = pick(event) {
            return found;
        }
    }
}

async fn register(number: &str) -> Phone {
    let options = RegistrationOptions {
        signal_servers: server::signal_servers(),
        phone_number: phonenumber::parse(None, number).expect("a valid number"),
        use_voice_call: false,
        captcha: None,
        force: true,
    };
    let phone = Manager::register(PddbStore::with_mock_backend(), options).await.expect("register");
    // Flatline sends no SMS: the code is the end of the number.
    phone.confirm_verification_code(&number[number.len() - 6..]).await.expect("confirm the code")
}

fn text(body: &str, timestamp: u64) -> ContentBody {
    ContentBody::DataMessage(DataMessage {
        body: Some(body.into()),
        timestamp: Some(timestamp),
        ..Default::default()
    })
}

/// Flatline now and then closes a new connection at once, with code 1000. A phone connects again and
/// repeats what it was sending, but presage leaves that to its caller. sigchat gets no such help here.
async fn send(phone: &mut Phone, to: ServiceId, body: &str, timestamp: u64) {
    for _ in 0..3 {
        match phone.send_message(to, text(body, timestamp), timestamp).await {
            Ok(()) => return,
            Err(e) if format!("{e:?}").contains("WsClosing") => {
                println!("           the server closed the connection of a phone, which sends again");
            }
            Err(e) => panic!("the phone could not send: {e:?}"),
        }
    }
    panic!("the server closed the connection of the phone three times");
}

async fn link_and_exchange_messages() {
    let unique = 2_000_000 + now_ms() % 7_000_000;
    let mut alice = step("Alice registers", register(&format!("+1415{unique}"))).await;
    let mut bob = step("Bob registers", register(&format!("+1212{unique}"))).await;

    let (commands, command_rx) = async_channel::unbounded();
    let (event_tx, events) = async_channel::unbounded();
    let _worker = run_signal_worker(PddbStore::with_mock_backend(), command_rx, event_tx);
    let command = |c| commands.try_send(c).expect("the worker should take commands");

    command(Cmd::LinkDevice { device_name: "sigchat test".into() });
    let address = step(
        "sigchat shows a link address",
        event(&events, |e| match e {
            Event::LinkUrl(address) => Some(address),
            Event::LinkError(reason) => panic!("no link address: {reason}"),
            _ => None,
        }),
    )
    .await;
    step("Bob approves it", bob.link_secondary(address.parse().expect("an address"))).await.expect("approve");
    step(
        "sigchat is linked",
        event(&events, |e| match e {
            Event::LinkComplete { .. } => Some(()),
            Event::LinkError(reason) => panic!("not linked: {reason}"),
            _ => None,
        }),
    )
    .await;

    command(Cmd::StartReceive);
    let bob_id = ServiceId::from(Aci::from(bob.registration_data().service_ids.aci));
    let sent = now_ms();
    step("Alice sends to Bob", send(&mut alice, bob_id, "hello", sent)).await;
    step(
        "sigchat receives it",
        event(&events, |e| match e {
            Event::Message { body, outgoing: false, .. } if body == "hello" => Some(()),
            _ => None,
        }),
    )
    .await;

    let alice_id = alice.registration_data().service_ids.aci.to_string();
    let inbox = alice.receive_messages().await.expect("Alice receives");
    futures::pin_mut!(inbox);
    for i in 1..=REPLIES {
        let (reply, sent) = (format!("reply {i}"), now_ms());
        command(Cmd::SendMessage { recipient: alice_id.clone(), body: reply.clone(), timestamp: sent });
        step(
            &format!("sigchat sends reply {i}"),
            event(&events, |e| match e {
                Event::SendComplete { timestamp } if timestamp == sent => Some(()),
                Event::SendError { reason, .. } => panic!("not sent: {reason}"),
                _ => None,
            }),
        )
        .await;
        step(&format!("Alice receives reply {i}"), async {
            loop {
                match inbox.next().await.expect("Alice stays connected") {
                    Received::Content(content) => match &content.body {
                        ContentBody::DataMessage(message) if message.body.as_deref() == Some(&reply) => break,
                        _ => {}
                    },
                    _ => {}
                }
            }
        })
        .await;
    }
}

#[test]
fn sigchat_links_and_exchanges_messages() {
    log::set_logger(Box::leak(Box::new(Log(Instant::now())))).expect("the only logger");
    log::set_max_level(log::LevelFilter::Debug);
    // presage's futures are too large for the stack of a test thread.
    let phones = thread::Builder::new().stack_size(16 << 20).spawn(|| {
        let executor: &'static LocalExecutor<'static> = Box::leak(Box::new(LocalExecutor::new()));
        transport::set_http_client(std::sync::Arc::new(server::http_client("sigchat-test".into())));
        transport::set_task_spawner(Box::new(|task| executor.spawn(task).detach()));
        presage::set_executor(executor);
        block_on(executor.run(link_and_exchange_messages()));
    });
    phones.expect("spawn").join().expect("the test should pass");
}
