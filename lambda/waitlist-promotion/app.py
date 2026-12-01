import os, json, logging
from datetime import datetime, timezone
import boto3, pymysql
logger=logging.getLogger(); logger.setLevel(logging.INFO)
ssm=boto3.client("ssm"); sm=boto3.client("secretsmanager")
PREFIX=os.environ.get("SSM_PREFIX","/medislot/dev").rstrip("/") + "/db"
def db():
    def param(k): return ssm.get_parameter(Name=f"{PREFIX}/{k}",WithDecryption=True)["Parameter"]["Value"]
    secret=json.loads(sm.get_secret_value(SecretId=param("secret-arn"))["SecretString"])
    return pymysql.connect(host=param("endpoint"),port=int(param("port")),user=param("username"),password=secret["password"],database=param("name"),cursorclass=pymysql.cursors.DictCursor,connect_timeout=10,autocommit=False)

from datetime import timedelta
ddb=boto3.resource("dynamodb"); events=boto3.client("events")
waitlist=ddb.Table(os.environ["WAITLIST_TABLE_NAME"]); offers=ddb.Table(os.environ["HOLD_OFFERS_TABLE_NAME"])
BUS=os.environ["EVENT_BUS_NAME"]
HOLD_MINUTES=int(os.environ.get("HOLD_MINUTES","15"))
def lambda_handler(event, context):
    records=event.get("Records",[])
    for record in records:
        body=json.loads(record.get("body","{}")); detail=body.get("detail",body)
        slot_id=str(detail.get("slotId") or detail.get("slot_id") or detail.get("old_slot_id") or "")
        event_id=str(detail.get("eventId") or detail.get("event_id") or record.get("messageId") or "")
        if not slot_id: logger.warning("Ignoring seat-freed event without slot id"); continue
        if event_id:
            marker_id = "EVENT#" + event_id
            try:
                offers.put_item(Item={"offer_id":marker_id,"status":"EVENT_PROCESSING","ttl":int(datetime.now(timezone.utc).timestamp())+86400},ConditionExpression="attribute_not_exists(offer_id)")
            except offers.meta.client.exceptions.ConditionalCheckFailedException:
                logger.info("Duplicate SlotSeatFreed event ignored: %s", event_id)
                continue
        try:
            promote(slot_id,event_id)
            if event_id:
                offers.update_item(Key={"offer_id":marker_id},UpdateExpression="SET #s=:done",ExpressionAttributeNames={"#s":"status"},ExpressionAttributeValues={":done":"EVENT_PROCESSED"})
        except Exception:
            if event_id:
                offers.delete_item(Key={"offer_id":marker_id},ConditionExpression="#s=:processing",ExpressionAttributeNames={"#s":"status"},ExpressionAttributeValues={":processing":"EVENT_PROCESSING"})
            raise
    return {"statusCode":200,"processed":len(records)}
def promote(slot_id,event_id):
    response=waitlist.query(KeyConditionExpression=boto3.dynamodb.conditions.Key("slot_id").eq(slot_id),ConsistentRead=True)
    entries=response.get("Items",[])
    while response.get("LastEvaluatedKey"):
        response=waitlist.query(KeyConditionExpression=boto3.dynamodb.conditions.Key("slot_id").eq(slot_id),ConsistentRead=True,ExclusiveStartKey=response["LastEvaluatedKey"]); entries += response.get("Items",[])
    for entry in entries:
        if entry.get("status") != "WAITING": continue
        now=datetime.now(timezone.utc); expires=now+timedelta(minutes=HOLD_MINUTES); offer_id=__import__("uuid").uuid4().hex
        connection=db()
        try:
            connection.begin()
            with connection.cursor() as cur:
                cur.execute("UPDATE appointment_slot SET held_count=held_count+1, status=CASE WHEN booked_count+held_count+1>=capacity THEN 'FULL' ELSE 'AVAILABLE' END, version=version+1 WHERE slot_id=%s AND status IN ('AVAILABLE','FULL') AND booked_count+held_count<capacity",(int(slot_id),))
                if cur.rowcount != 1: connection.rollback(); return False
                cur.execute("INSERT INTO appointment_slot_holds (offer_id,slot_id,patient_id,status,expires_at) VALUES (%s,%s,%s,'ACTIVE',%s)",(offer_id,int(slot_id),str(entry["patient_id"]),expires.replace(tzinfo=None)))
            # Commit the RDS reservation before touching DynamoDB. If the
            # following DynamoDB claim fails, the compensation transaction
            # releases this exact offer_id from the SQL hold ledger.
            connection.commit()
            try:
                waitlist.update_item(Key={"slot_id":slot_id,"joined_key":entry["joined_key"]},UpdateExpression="SET #s=:offered, offer_id=:oid, offered_at=:now",ConditionExpression="#s=:waiting",ExpressionAttributeNames={"#s":"status"},ExpressionAttributeValues={":offered":"OFFERED",":waiting":"WAITING",":oid":offer_id,":now":now.isoformat()})
                offers.put_item(Item={"offer_id":offer_id,"slot_id":slot_id,"patient_id":str(entry["patient_id"]),"waitlist_id":entry["waitlist_id"],"joined_key":entry["joined_key"],"status":"ACTIVE","created_at":now.isoformat(),"expires_at":expires.isoformat(),"ttl":int(expires.timestamp()),"source_event_id":event_id},ConditionExpression="attribute_not_exists(offer_id)")
            except Exception:
                try:
                    waitlist.update_item(Key={"slot_id":slot_id,"joined_key":entry["joined_key"]},UpdateExpression="SET #s=:waiting REMOVE offer_id, offered_at",ConditionExpression="#s=:offered",ExpressionAttributeNames={"#s":"status"},ExpressionAttributeValues={":waiting":"WAITING",":offered":"OFFERED"})
                except Exception: logger.exception("Could not restore waitlist entry after offer write failure")
                connection.begin()
                with connection.cursor() as cur:
                    cur.execute("UPDATE appointment_slot_holds SET status='RELEASED' WHERE offer_id=%s AND status='ACTIVE'",(offer_id,))
                    if cur.rowcount == 1: cur.execute("UPDATE appointment_slot SET held_count=GREATEST(held_count-1,0), version=version+1 WHERE slot_id=%s",(int(slot_id),))
                connection.commit(); logger.exception("DynamoDB offer creation failed; seat reservation compensated"); continue
            events.put_events(Entries=[{"EventBusName":BUS,"Source":"medislot.waitlist","DetailType":"WaitlistOfferCreated","Detail":json.dumps({"offerId":offer_id,"slotId":slot_id,"patientId":str(entry["patient_id"]),"waitlistId":entry["waitlist_id"],"expiresAt":expires.isoformat()})}])
            logger.info("Created offer %s for slot %s",offer_id,slot_id); return True
        except Exception:
            connection.rollback(); raise
        finally: connection.close()
    return False
