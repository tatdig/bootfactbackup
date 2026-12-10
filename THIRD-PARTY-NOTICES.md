# Third-party software

Bootfact Backup is licensed under the AGPL-3.0 ([LICENSE](LICENSE)). It ships no
third-party code in this repository: the web interface bundles no libraries, and
the libraries below are downloaded at install time, each checked against the hash
recorded in `deploy/requirements.lock`. All are under licences compatible with the
AGPL-3.0.

## Python libraries (deploy/requirements.lock)

| Library | Version | Licence | Source |
|---|---|---|---|
| annotated-doc | 0.0.5 | MIT | https://github.com/fastapi/annotated-doc |
| annotated-types | 0.8.0 | MIT | https://github.com/annotated-types/annotated-types |
| anyio | 4.15.1 | MIT | https://github.com/agronholm/anyio |
| click | 8.5.0 | BSD-3-Clause | https://github.com/pallets/click |
| fastapi | 0.141.1 | MIT | https://github.com/fastapi/fastapi |
| h11 | 0.16.0 | MIT | https://github.com/python-hyper/h11 |
| idna | 3.19 | BSD-3-Clause | https://github.com/kjd/idna |
| pydantic | 2.13.5 | MIT | https://github.com/pydantic/pydantic |
| pydantic_core | 2.46.5 | MIT | https://github.com/pydantic/pydantic |
| pyvmomi | 9.1.1.0 | Apache-2.0 | https://github.com/vmware/pyvmomi |
| PyYAML | 6.0.3 | MIT | https://github.com/yaml/pyyaml |
| setuptools | 84.0.0 | MIT | https://github.com/pypa/setuptools |
| starlette | 1.6.0 | BSD-3-Clause | https://github.com/Kludex/starlette |
| typing_extensions | 4.16.0 | PSF-2.0 | https://github.com/python/typing_extensions |
| typing-inspection | 0.4.4 | MIT | https://github.com/pydantic/typing-inspection |
| uvicorn | 0.52.4 | BSD-3-Clause | https://github.com/Kludex/uvicorn |

setuptools only builds the backend at install time. pyvmomi is installed but not
used by this release (it serves Bootfact's VMware support, which is not part of
it).

## Taken from your distribution

The installs use the operating system's own packages, from your distribution's
repositories and under their own licences: Python 3.11, httpd, PHP, OpenSSH,
OpenSSL, nbdkit, qemu-img and zstd on the manager; libvirt and QEMU on a KVM host;
Docker and Compose on a Docker host. The manager's container image is built on your
machine from `rockylinux/rockylinux:9`, and its database runs the official
`mariadb` image.
