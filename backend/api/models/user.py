from __future__ import annotations
 
import enum
import uuid
from datetime import datetime, timezone
 
from sqlalchemy import (
    Boolean, Column, DateTime, Enum, ForeignKey,
    String, Text, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, relationship
 
 
class Base(DeclarativeBase):
    pass
 
 
class OrgRole(str, enum.Enum):
    ADMIN  = "admin"   # can manage members, rotate/delete credentials
    MEMBER = "member"  # can read credential names, use in pipelines
 
 
class User(Base):
    __tablename__ = "users"
 
    id             = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email          = Column(String(255), unique=True, nullable=False, index=True)
    display_name   = Column(String(255), nullable=True)
    entra_oid      = Column(String(255), unique=True, nullable=True, index=True)
    # hashed password — only used for users who don't authenticate via Entra ID
    password_hash  = Column(String(255), nullable=True)
    is_active      = Column(Boolean, default=True, nullable=False)
    created_at     = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
 
    memberships    = relationship("OrgMembership", foreign_keys="[OrgMembership.user_id]", back_populates="user", cascade="all, delete-orphan")
    # personal vault name stored for quick lookup
    personal_vault_name = Column(String(128), nullable=True)
 
    def __repr__(self):
        return f"<User {self.email}>"
 
 
class Organization(Base):
    __tablename__ = "organizations"
 
    id          = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name        = Column(String(255), unique=True, nullable=False)
    slug        = Column(String(128), unique=True, nullable=False, index=True)
    vault_name  = Column(String(128), nullable=True)   # set after vault is provisioned
    created_at  = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
 
    memberships = relationship("OrgMembership", back_populates="organization", cascade="all, delete-orphan")
 
    def __repr__(self):
        return f"<Organization {self.slug}>"
 
 
class OrgMembership(Base):
    __tablename__ = "org_memberships"
    __table_args__ = (UniqueConstraint("user_id", "org_id"),)
 
    id         = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id    = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    org_id     = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    role       = Column(Enum(OrgRole), nullable=False, default=OrgRole.MEMBER)
    invited_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    joined_at  = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
 
    user         = relationship("User", foreign_keys=[user_id], back_populates="memberships")
    organization = relationship("Organization", back_populates="memberships")
 
    def __repr__(self):
        return f"<OrgMembership user={self.user_id} org={self.org_id} role={self.role}>"