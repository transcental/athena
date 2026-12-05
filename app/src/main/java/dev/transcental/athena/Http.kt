package dev.transcental.athena

import android.content.Context
import okhttp3.OkHttpClient
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.decodeCertificatePem
import java.net.InetSocketAddress
import java.net.Proxy
import java.util.concurrent.TimeUnit

/**
 * HTTP clients. Android 6's trust store is missing current roots (ISRG Root X1 for
 * Let's Encrypt, the GTS roots behind Cloudflare), so the app trusts the platform roots
 * plus the PEMs bundled in res/raw.
 */
object Http {
    private val bundledRoots = listOf(
        R.raw.isrg_root_x1, R.raw.isrg_root_x2,
        R.raw.gts_root_r1, R.raw.gts_root_r2, R.raw.gts_root_r3, R.raw.gts_root_r4,
    )

    lateinit var client: OkHttpClient
        private set

    fun init(context: Context) {
        val certs = HandshakeCertificates.Builder().addPlatformTrustedCertificates()
        for (id in bundledRoots) {
            val pem = context.resources.openRawResource(id).bufferedReader().use { it.readText() }
            certs.addTrustedCertificate(pem.decodeCertificatePem())
        }
        val handshake = certs.build()
        client = OkHttpClient.Builder()
            .sslSocketFactory(handshake.sslSocketFactory(), handshake.trustManager)
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(30, TimeUnit.SECONDS)
            .addInterceptor { chain ->
                // Cloudflare in front of Home Assistant rejects some default user agents
                chain.proceed(chain.request().newBuilder().header("User-Agent", "athena/${BuildConfig.VERSION_NAME}").build())
            }
            .build()
    }

    /** Client for long-polls: the server holds the request open for up to ~50 s. */
    fun longPoll(proxy: String): OkHttpClient =
        (if (proxy.isNotEmpty()) viaProxy(proxy) else client).newBuilder()
            .readTimeout(75, TimeUnit.SECONDS)
            .build()

    /** Client for tailnet hosts, reached through the frame's tailscaled HTTP proxy ("host:port"). */
    fun viaProxy(proxy: String): OkHttpClient {
        val (host, port) = proxy.split(":")
        return client.newBuilder()
            .proxy(Proxy(Proxy.Type.HTTP, InetSocketAddress(host, port.toInt())))
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(10, TimeUnit.SECONDS)
            .build()
    }
}
