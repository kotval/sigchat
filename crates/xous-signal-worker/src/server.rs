//! The server that sigchat connects to: Signal's own, or with the feature `custom-server` the one
//! that the file named by `SIGCHAT_SERVER_FILE` describes at build time.

use presage::libsignal_service::configuration::SignalServers;
use xous_net_bridge::SyncHttpClient;

#[cfg(not(feature = "custom-server"))]
mod chosen {
    use xous_net_bridge::signal_production_roots;

    use super::*;

    pub fn signal_servers() -> SignalServers { SignalServers::Production }

    pub fn service_host() -> &'static str { "chat.signal.org" }

    pub fn http_client(user_agent: String) -> SyncHttpClient {
        SyncHttpClient::new(signal_production_roots(), user_agent)
    }
}

#[cfg(feature = "custom-server")]
mod chosen {
    use std::sync::LazyLock;

    use presage::libsignal_service::configuration::{CustomServer, set_custom_server};
    use xous_net_bridge::parse_pem_roots;

    use super::*;

    const DESCRIPTION: &str = include_str!(env!(
        "SIGCHAT_SERVER_FILE",
        "the feature custom-server needs SIGCHAT_SERVER_FILE, the absolute path of a server description"
    ));

    static SERVER: LazyLock<CustomServer> = LazyLock::new(|| {
        let server: CustomServer =
            serde_json::from_str(DESCRIPTION).expect("SIGCHAT_SERVER_FILE should describe a server");
        set_custom_server(server.clone()).expect("the keys in SIGCHAT_SERVER_FILE should be valid");
        server
    });

    pub fn signal_servers() -> SignalServers {
        LazyLock::force(&SERVER);
        SignalServers::Custom
    }

    pub fn service_host() -> &'static str { SERVER.service_url.host_str().unwrap_or("custom server") }

    pub fn http_client(user_agent: String) -> SyncHttpClient {
        // An account that is already linked connects without asking for signal_servers.
        let roots = parse_pem_roots(SERVER.certificate_authority.as_bytes())
            .expect("the certificate in SIGCHAT_SERVER_FILE should parse");
        assert!(!roots.is_empty(), "SIGCHAT_SERVER_FILE holds no certificate");
        SyncHttpClient::new(roots, user_agent)
    }
}

pub use chosen::*;
