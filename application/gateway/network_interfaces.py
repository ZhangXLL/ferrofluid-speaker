"""Local adapter inventory and immutable selection; no packets or DNS."""
from dataclasses import dataclass
import ipaddress

from .core import Rejected
from .network_discovery import Interface


@dataclass(frozen=True)
class LocalInterface:
    interface: Interface
    adapter_id: str
    index: int

    def label(self):
        return self.interface.identifier+' · '+self.interface.address+' · '+self.interface.subnet


def local_interfaces():
    try:
        from ifaddr import get_adapters
        return adapter_interfaces(get_adapters())
    except (ImportError,OSError):
        raise Rejected('NET_INTERFACE_ENUMERATION_UNAVAILABLE') from None


def adapter_interfaces(adapters):
    result=set()
    for adapter in adapters:
        for address in adapter.ips:
            if not address.is_IPv4:continue
            try:
                subnet=str(ipaddress.IPv4Network((address.ip,address.network_prefix),strict=False))
                interface=Interface(address.nice_name,address.ip,subnet)
                interface.network()
            except (Rejected,ValueError,TypeError):continue
            result.add(LocalInterface(interface,adapter.name,adapter.index))
    return tuple(sorted(result,key=lambda row:(row.interface.identifier,row.interface.address,row.adapter_id)))


class InterfaceSelection:
    def __init__(self,interface,provider=local_interfaces):
        matches=[row for row in provider() if row.interface==interface]
        if len(matches)!=1:
            raise Rejected('NET_INTERFACE_NOT_CURRENT' if not matches else 'NET_INTERFACE_AMBIGUOUS')
        self.selected=matches[0]
        self.provider=provider
        self.invalidated=False

    def current(self):
        if self.invalidated:return False
        try:valid=self.provider().count(self.selected)==1
        except (Rejected,OSError):valid=False
        if not valid:self.invalidated=True
        return valid

    def require_current(self):
        if not self.current():raise Rejected('NET_INTERFACE_CHANGED')
