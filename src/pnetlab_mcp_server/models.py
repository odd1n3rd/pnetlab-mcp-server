"""Pydantic models for PNETLab API entities and MCP tool inputs."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


class NodeType(str, Enum):
    """Node virtualisation type."""

    QEMU = "qemu"
    DYNAMIPS = "dynamips"
    IOL = "iol"
    DOCKER = "docker"
    VPCS = "vpcs"


class AddNodeInput(BaseModel):
    """Parameters for adding a node to a PNETLab lab."""

    lab_path: str = Field(description="Lab path (e.g. '/My Lab.unl')")
    template: str = Field(description="Template key (e.g. 'vpcs', 'i86bi_linux_l3', 'c3725')")
    name: str = Field(default="", description="Node display name (auto if empty)")
    node_type: str = Field(default="iol", description="qemu | dynamips | iol | docker | vpcs")
    ram: int = Field(default=1024, description="RAM in MB")
    cpu: int = Field(default=1, description="vCPU count")
    ethernet: int = Field(
        default=1,
        description="Ethernet interface groups. For IOL, 1 group = ports e0/0..e0/3.",
    )
    serial: int = Field(default=0, description="Serial interface count")
    image: str = Field(
        default="", description="Specific image filename (template default if empty)"
    )
    icon: str = Field(
        default="Router.png", description="Canvas icon (e.g. Router.png, Switch.png, Desktop.png)"
    )
    nvram: int = Field(default=1024, description="NVRAM in KB (IOL/dynamips)")
    console: str = Field(default="telnet", description="Console type")
    left: int = Field(default=100, description="Canvas X position")
    top: int = Field(default=200, description="Canvas Y position")
    config: str = Field(
        default="0", description="Startup-config: '1'=enabled (loads on boot, IOL only), '0'=none"
    )
    delay: int = Field(default=0, description="Boot delay in seconds")
