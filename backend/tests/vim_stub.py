"""A minimal stand-in for pyVmomi's vim and a ServiceContent's container views."""

from types import SimpleNamespace

vim = SimpleNamespace(Datastore="Datastore", VirtualMachine="VirtualMachine")


class _View:
    def __init__(self, items):
        self.view = items

    def Destroy(self):  # noqa: N802 - pyVmomi's name
        pass


def content(datastores, vms):
    def create(root, types, recursive):
        return _View(datastores if types == [vim.Datastore] else vms)
    return SimpleNamespace(rootFolder=object(), viewManager=SimpleNamespace(CreateContainerView=create))
