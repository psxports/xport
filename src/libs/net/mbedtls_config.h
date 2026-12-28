#ifndef XPORT_MBEDTLS_CONFIG_H
#define XPORT_MBEDTLS_CONFIG_H

// the upstream dtls adapter references this extension even with media disabled
#define MBEDTLS_SSL_DTLS_SRTP

#endif
