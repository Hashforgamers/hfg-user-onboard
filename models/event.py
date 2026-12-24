from sqlalchemy import Column, BigInteger, String, Text, Boolean, DateTime, Numeric, Integer, ForeignKey
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
import uuid
from db.extensions import db

class EventStatus:
    DRAFT = "draft"
    PUBLISHED = "published"
    ONGOING = "ongoing"
    COMPLETED = "completed"
    CANCELED = "canceled"

class Event(db.Model):
    __tablename__ = 'events'
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # A tournament belongs to a cafe (vendor_id) or to a verified esports organizer (organizer_id), never both.
    vendor_id = Column(BigInteger, ForeignKey('vendors.id', ondelete='CASCADE'), nullable=True, index=True)
    organizer_id = Column(BigInteger)
    venue_type = Column(String(16), default="venue", server_default="venue", nullable=False)  # venue | online
    venue = Column(String(300))
    stream_url = Column(Text)
    discord_url = Column(Text)
    entry_approval = Column(Boolean, default=False, server_default="false", nullable=False)
    # {placement: [points for 1st, 2nd, ...], kill: points}; empty for cafe tournaments.
    points_system = Column(JSONB)
    title = Column(String(200), nullable=False)
    description = Column(Text)
    start_at = Column(DateTime(timezone=True), nullable=False)
    end_at = Column(DateTime(timezone=True), nullable=False)
    registration_fee = Column(Numeric(10,2), default=0, nullable=False)
    currency = Column(String(8), default="INR", nullable=False)
    game = Column(String(64), default="valorant", nullable=False)
    format = Column(String(64), default="single_elimination", nullable=False)
    prize_pool = Column(Numeric(12,2), default=0, nullable=False)
    team_size = Column(Integer, default=5, nullable=False)
    match_rules = Column(Text)
    region = Column(String(80))
    server = Column(String(80))
    check_in_starts_at = Column(DateTime(timezone=True))
    check_in_ends_at = Column(DateTime(timezone=True))
    map_pool = Column(JSONB, default=list)
    veto_mode = Column(String(64), default="none", nullable=False)
    registration_deadline = Column(DateTime(timezone=True))
    capacity_team = Column(Integer)
    capacity_player = Column(Integer)
    banner_image_url   = Column(Text)           # ← NEW
    banner_public_id   = Column(Text)
    min_team_size = Column(Integer, default=1, nullable=False)
    max_team_size = Column(Integer, default=5, nullable=False)
    allow_solo = Column(Boolean, default=False, nullable=False)
    allow_individual = Column(Boolean, default=False, nullable=False)
    qr_code_url = Column(Text)
    status = Column(String(24), default=EventStatus.DRAFT, nullable=False)
    visibility = Column(Boolean, default=True, nullable=False)
    # Who pays for the prize. It never comes out of entry fees.
    prize_source = Column(String(24), default="cafe", server_default="cafe", nullable=False)
    sponsor_name = Column(String(120))
    # Brands shown with the tournament: [{name, logo_url, url, presenter}], at most one presenter, which is first.
    sponsors = Column(JSONB, default=list, server_default="[]", nullable=False)
    prize_breakdown = Column(JSONB, default=list, server_default="[]", nullable=False)
    # 'at_cafe' (staff collect it) or 'online' (payment gateway, older tournaments).
    payment_mode = Column(String(24), default="online", server_default="online", nullable=False)
    # When the cafe accepted the notice about charging a fee on a tournament with a prize.
    fee_prize_ack_at = Column(DateTime(timezone=True))
    cancel_reason = Column(Text)
    canceled_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    teams = relationship('Team', back_populates='event', cascade="all, delete-orphan")
    registrations = relationship('Registration', back_populates='event', cascade="all, delete-orphan")

    __table_args__ = (
        db.CheckConstraint('min_team_size <= max_team_size', name='ck_event_team_size_range'),
    )
